"""FastAPI application: routes, WebSocket, device orchestration."""
from __future__ import annotations
import json, time, asyncio, threading
from pathlib import Path
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Query
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse, Response, JSONResponse
import cv2

from .state import state, state_lock, bus, register_frame_queue, unregister_frame_queue, broadcast_frame, get_raw16_frame
from .sim import SimCamera
from .filters import FilterPipeline, get_pipeline
from .pumps import create_pump_controller
from .stage import create_stage_controller
from .scripts import ScriptEngine, list_scripts, load_script, save_script, delete_script, ScriptError
from .trackers import TrackerEngine, ChannelTracker
from .datalogger import DataLogger
from .video import VideoSaver
from .watchdog import DeviceWatchdog, DeviceState
from .session_logger import SessionLogger
from .state import get_latest_frame

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
app = FastAPI(title="MALDI-WEB", version="0.1.0")
static_dir = ROOT / "static"
static_dir.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

# P4: structured error for anything unhandled
@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc):
    return JSONResponse(status_code=500, content={"detail": f"Internal error: {exc}"})

# Device globals
_sim_camera: SimCamera | None = None
_camera_thread: threading.Thread | None = None
_pump: any = None
_datalogger: DataLogger | None = None
_stage: any = None
_script_engine: ScriptEngine | None = None
_filter_pipeline = get_pipeline()  # singleton shared with camera/sim producers
_tracker_engine = TrackerEngine()
_video_saver = VideoSaver()
_watchdog = DeviceWatchdog()
_session_logger: SessionLogger | None = None
_main_loop: asyncio.AbstractEventLoop | None = None
_script_cache: dict[str, tuple[float, list[dict]]] = {}
_SCRIPT_CACHE_TTL = 5.0

def _load_script_cached(name):
    """Load a script without doing filesystem I/O on the event loop."""
    now = time.monotonic()
    cached = _script_cache.get(name)
    if cached and now - cached[0] < _SCRIPT_CACHE_TTL:
        return cached[1]
    commands = load_script(SCRIPTS_DIR, name)
    _script_cache[name] = (now, commands)
    return commands

def _load_config():
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except Exception:
        return {"sim": True}

def _save_config(cfg: dict):
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)

# ── Startup / Shutdown ──────────────────────────────────────────
def _device_label(obj, sim: bool) -> str:
    """Honest per-device status for the header chips."""
    if sim:
        return "sim"
    return "connected" if obj is not None and type(obj).__name__ != "SimPump" and type(obj).__name__ != "SimStage" else "fallback-sim"


def _start_all_devices(cfg: dict | None = None):
    """(Re)create camera + pump + stage + script engine from config. Used at
    startup, by Restart, and by Config Apply — no process restart needed."""
    global _sim_camera, _camera_thread, _pump, _stage, _script_engine
    cfg = cfg if cfg is not None else _load_config()
    _stop_camera_sources()
    if hasattr(_pump, "close"):
        _pump.close()
    sim = bool(cfg.get("sim", True))
    _sim_camera = None
    _camera_thread = None
    if sim:
        clip = cfg.get("sim_clip") or ""
        if cfg.get("sim_source", "clip") == "clip" and clip and (ROOT / clip).is_file():
            from .camera import VideoLoader
            _camera_thread = VideoLoader(str(ROOT / clip))
            _camera_thread.start()
            print(f"[devices] SIM clip source: {clip}")
        else:
            _sim_camera = SimCamera(fps=60)
            _sim_camera.start()
            print("[devices] SIM procedural source")
    else:
        from .camera import CameraThread
        _camera_thread = CameraThread()
        _camera_thread.start()
        print("[devices] live camera requested")
    _pump = create_pump_controller(sim)
    _stage = create_stage_controller(sim)
    _script_engine = ScriptEngine(_pump, _stage)
    with state_lock:
        state.sim = sim
        state.devices.camera = "streaming" if sim else "connecting"
        state.devices.pumps = _device_label(_pump, sim)
        state.devices.stage = _device_label(_stage, sim)
        state.last_error = ""
    print(f"[devices] Pumps={state.devices.pumps} Stage={state.devices.stage} sim={sim}")


@app.on_event("startup")
async def startup():
    cfg = _load_config()
    _start_all_devices(cfg)
    global _session_logger
    _session_logger = SessionLogger(log_dir=str(ROOT / "logs"))
    _watchdog.register_device("camera", expected_hz=30.0, on_state_change=_on_device_state)
    _watchdog.register_device("pumps", expected_hz=5.0, on_state_change=_on_device_state)
    _watchdog.register_device("stage", expected_hz=5.0, on_state_change=_on_device_state)
    _watchdog.start_monitoring()
    _load_trackers()

def _on_device_state(name, new_state, message):
    with state_lock:
        state.last_error = f"{name}: {new_state.value}: {message}"
    if _session_logger:
        _session_logger.log_event("watchdog", {"device": name, "state": new_state.value, "message": message})

def _load_trackers():
    path = ROOT / "trackers.json"
    if path.is_file():
        try:
            with open(path) as f:
                _tracker_engine.load_dict(json.load(f))
            print(f"[trackers] Loaded {len(_tracker_engine.trackers)} tracker(s)")
        except Exception as e:
            print(f"[trackers] Load error: {e}")

def _save_trackers():
    with open(ROOT / "trackers.json", "w") as f:
        json.dump(_tracker_engine.as_dict(), f, indent=2)

@app.on_event("shutdown")
async def shutdown():
    if _sim_camera:
        _sim_camera.stop()
    if _camera_thread:
        _camera_thread.stop()
    if hasattr(_pump, "close"):
        _pump.close()
    if hasattr(_stage, "close"):
        _stage.close()
    if _script_engine:
        _script_engine.stop()
    if state.recording:
        _video_saver.stop()
        with state_lock:
            state.recording = False
    _watchdog.stop_monitoring()

# ── Page routes ─────────────────────────────────────────────────
@app.get("/")
async def index():
    return FileResponse(str(static_dir / "index.html"))

# ── Config ──────────────────────────────────────────────────────
@app.get("/api/config")
async def get_config():
    return _load_config()

@app.post("/api/config")
async def post_config(data: dict):
    cfg = _load_config()
    cfg.update(data)
    _save_config(cfg)
    return {"ok": True}

# ── State ───────────────────────────────────────────────────────
@app.get("/api/state")
async def get_state():
    with state_lock:
        return json.loads(state.to_json())

# ── Pumps ───────────────────────────────────────────────────────
@app.post("/api/pumps/{idx}/pressure")
async def set_pressure(idx: int, value: float = Query(...)):
    if not _pump:
        raise HTTPException(503, "Pumps not initialized")
    if idx < 0 or idx >= _pump.num_channels:
        raise HTTPException(400, "Invalid channel index")
    _pump.set_pressure(idx, value)
    with state_lock:
        state.pump_setpoints[idx] = value
    return {"ok": True}

@app.post("/api/pumps/{idx}/apply")
async def apply_pump(idx: int, value: float = Query(...)):
    """Alias of set_pressure mirroring the Qt 'Apply Pressure' button."""
    return await set_pressure(idx, value)

@app.post("/api/pumps/{idx}/zero")
async def zero_pump(idx: int):
    if not _pump:
        raise HTTPException(503, "Pumps not initialized")
    _pump.zero(idx)
    return {"ok": True}

@app.post("/api/pumps/{idx}/calibrate")
async def calibrate_pump(idx: int):
    if not _pump:
        raise HTTPException(503, "Pumps not initialized")
    _pump.calibrate(idx)
    return {"ok": True}

@app.get("/api/pumps")
async def get_pumps():
    if not _pump:
        return {"pressures": [], "num_channels": 0, "ranges": []}
    pressures = [_pump.get_pressure(i) for i in range(_pump.num_channels)]
    ranges = []
    for i in range(_pump.num_channels):
        try:
            lo, hi = _pump.get_range(i)
        except Exception:
            lo, hi = 0, 1000
        ranges.append([lo, hi])
    return {"pressures": pressures, "num_channels": _pump.num_channels, "ranges": ranges}

# ── Stage ───────────────────────────────────────────────────────
@app.get("/api/stage")
async def get_stage():
    if not _stage:
        return {"x": 0, "y": 0, "z": 0, "settings": {}}
    x, y, z = _stage.get_position()
    with state_lock:
        state.stage_x, state.stage_y, state.stage_z = x, y, z
    return {"x": x, "y": y, "z": z, "settings": getattr(_stage, "settings", {})}

@app.post("/api/stage/move_abs")
async def stage_move_abs(axis: str = Query(...), value: float = Query(...)):
    if not _stage:
        raise HTTPException(503, "Stage not initialized")
    if axis not in ("x", "y", "z"):
        raise HTTPException(400, "Axis must be x, y, or z")
    _stage.move_abs(axis, value)
    return {"ok": True}

@app.post("/api/stage/move_rel")
async def stage_move_rel(axis: str = Query(...), delta: float = Query(...)):
    if not _stage:
        raise HTTPException(503, "Stage not initialized")
    if axis not in ("x", "y", "z"):
        raise HTTPException(400, "Axis must be x, y, or z")
    _stage.move_rel(axis, delta)
    return {"ok": True}

@app.post("/api/stage/zero")
async def stage_zero(axis: str = Query(None)):
    if not _stage:
        raise HTTPException(503, "Stage not initialized")
    if axis and axis not in ("x", "y", "z"):
        raise HTTPException(400, "Axis must be x, y, or z")
    _stage.zero(axis)
    return {"ok": True, "axis": axis or "all"}

@app.post("/api/stage/settings")
async def stage_settings(data: dict):
    """Per-axis motion settings: {axis, speed, accel, stepsize} (Qt parity)."""
    if not _stage:
        raise HTTPException(503, "Stage not initialized")
    axis = data.get("axis", "")
    if axis not in ("x", "y", "z"):
        raise HTTPException(400, "Axis must be x, y, or z")
    try:
        _stage.set_settings(axis, speed=data.get("speed"),
                            accel=data.get("accel"), stepsize=data.get("stepsize"))
    except Exception as e:
        raise HTTPException(500, f"Stage settings failed: {e}")
    return {"ok": True, "settings": _stage.settings[axis]}

# ── Camera ──────────────────────────────────────────────────────
def _stop_camera_sources():
    global _sim_camera, _camera_thread
    if _sim_camera:
        _sim_camera.stop()
        _sim_camera = None
    if _camera_thread:
        _camera_thread.stop()
        _camera_thread = None
    with state_lock:
        state.devices.camera = "stopped"


def _start_configured_source():
    """Start the camera source per config: sim clip, sim procedural, or real."""
    global _sim_camera, _camera_thread
    cfg = _load_config()
    if cfg.get("sim", True):
        clip = cfg.get("sim_clip") or ""
        if cfg.get("sim_source", "clip") == "clip" and clip and (ROOT / clip).is_file():
            from .camera import VideoLoader
            _camera_thread = VideoLoader(str(ROOT / clip))
            _camera_thread.start()
            print(f"[camera] SIM clip source: {clip}")
            return
        _sim_camera = SimCamera(fps=60)
        _sim_camera.start()
        print("[camera] SIM procedural source")
    else:
        from .camera import CameraThread
        _camera_thread = CameraThread()
        _camera_thread.start()


@app.get("/api/recordings")
async def list_recordings():
    """List loadable video files under recordings/ (for test playback)."""
    RECORDINGS_DIR.mkdir(exist_ok=True)
    exts = {".mkv", ".mp4", ".avi", ".mov"}
    return sorted(str(p.relative_to(ROOT)) for p in RECORDINGS_DIR.iterdir()
                  if p.is_file() and p.suffix.lower() in exts)


@app.post("/api/camera/start")
async def camera_start(filepath: str = Query(None)):
    _stop_camera_sources()
    if filepath:
        from .camera import VideoLoader
        global _camera_thread
        _camera_thread = VideoLoader(filepath)
        _camera_thread.start()
    else:
        _start_configured_source()
    return {"ok": True, "source": filepath or "configured"}


@app.post("/api/camera/stop")
async def camera_stop():
    _stop_camera_sources()
    return {"ok": True}


@app.post("/api/system/restart-camera")
async def restart_camera():
    """Hot-swap ALL devices with current saved config (Restart button)."""
    _start_all_devices()
    t = type(_camera_thread).__name__ if _camera_thread else ("SimCamera" if _sim_camera else "none")
    src = {"VideoLoader": "sim-clip", "SimCamera": "sim-procedural", "CameraThread": "live"}.get(t, t)
    return {"ok": True, "source": src}


@app.post("/api/system/apply-config")
async def apply_config(data: dict):
    """Apply a config dict immediately (test before Save): rebuilds camera,
    pumps, stage; does NOT write config.json. Empty body = saved config.
    Partial dicts are merged over the saved config."""
    base = _load_config()
    base.update(data or {})
    _start_all_devices(base)
    t = type(_camera_thread).__name__ if _camera_thread else ("SimCamera" if _sim_camera else "none")
    src = {"VideoLoader": "sim-clip", "SimCamera": "sim-procedural", "CameraThread": "live"}.get(t, t)
    return {"ok": True, "source": src, "sim": bool(state.sim),
            "pumps": state.devices.pumps, "stage": state.devices.stage}


@app.post("/api/devices/refresh")
async def devices_refresh():
    """Force re-detection: pylon enumeration; swap sim↔real accordingly (Qt parity)."""
    found = []
    try:
        from .camera import HAS_PYPYLON
        if HAS_PYPYLON:
            from pypylon import pylon as py
            found = [d.GetFriendlyName() for d in py.TlFactory.GetInstance().EnumerateDevices()]
    except Exception as e:
        print(f"[devices] enumerate error: {e}")
    cfg = _load_config()
    if found:
        cfg["sim"] = False
    else:
        cfg["sim"] = True
    _start_all_devices(cfg)
    return {"ok": True, "cameras": found, "sim": bool(state.sim)}

@app.get("/api/camera/info")
async def camera_info():
    with state_lock:
        return {
            "fps": state.fps,
            "exposure": state.camera_exposure,
            "gain": state.camera_gain,
            "device": state.devices.camera,
        }

@app.post("/api/camera/settings")
async def camera_settings(data: dict):
    """Apply exposure/gain/width/height to the active camera (Qt Camera Controls)."""
    cam = _sim_camera or _camera_thread
    allowed = {k: data[k] for k in ("exposure", "gain", "width", "height", "fps", "bit_depth") if k in data}
    if not allowed:
        raise HTTPException(400, "No recognized settings in body (exposure/gain/width/height/fps)")
    try:
        with state_lock:
            if "exposure" in allowed:
                state.camera_exposure = int(allowed["exposure"])
            if "gain" in allowed:
                state.camera_gain = int(allowed["gain"])
        if cam is not None and hasattr(cam, "set_settings"):
            cam.set_settings(**allowed)
        else:
            raise HTTPException(503, "No active camera")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Camera settings failed: {e}")
    return {"ok": True, "applied": allowed}

# ── Filters ─────────────────────────────────────────────────────
@app.get("/api/filters")
async def get_filters():
    return {"filters": _filter_pipeline.as_list(),
            "order": _filter_pipeline.order}

@app.post("/api/filters/order")
async def set_filter_order(order: list[str]):
    _filter_pipeline.set_order(order)
    return {"ok": True, "order": _filter_pipeline.order}

@app.post("/api/filters/set")
async def set_filter(data: dict):
    """{name, enabled, params} — enable/disable + live params (Qt parity)."""
    try:
        _filter_pipeline.set(data.get("name", ""), bool(data.get("enabled")),
                             data.get("params") or {})
    except KeyError as e:
        raise HTTPException(400, str(e))
    f = _filter_pipeline.get(data.get("name", ""))
    return {"ok": True, "filter": {k: f[k] for k in ("name", "enabled", "params")}}

# ── Histogram ROI (Qt pre-processing parity) ────────────────────
_histogram_roi: list | None = None  # [x1, y1, x2, y2] in frame px

@app.post("/api/histogram/roi")
async def set_histogram_roi(data: dict):
    global _histogram_roi
    roi = data.get("roi")
    if roi is None:
        _histogram_roi = None
        get_pipeline().roi = None
        return {"ok": True, "roi": None}
    try:
        x1, y1, x2, y2 = (int(v) for v in roi)
    except Exception:
        raise HTTPException(400, "roi must be [x1,y1,x2,y2]")
    if x2 - x1 < 4 or y2 - y1 < 4:
        raise HTTPException(400, "ROI too small")
    _histogram_roi = [x1, y1, x2, y2]
    # ROI-scoped filters (histogram mask / log / frame diff) apply inside ROI
    get_pipeline().roi = tuple(_histogram_roi)
    return {"ok": True, "roi": _histogram_roi}

@app.get("/api/histogram")
async def get_histogram():
    frame = get_latest_frame()
    if frame is None:
        return {"bins": [0] * 256, "roi": _histogram_roi}
    return {"bins": _filter_pipeline.histogram(frame, _histogram_roi), "roi": _histogram_roi}

# ── Scripts ─────────────────────────────────────────────────────
SCRIPTS_DIR = ROOT / "scripts"

@app.get("/api/scripts")
async def get_scripts():
    return {"scripts": list_scripts(SCRIPTS_DIR)}

@app.get("/api/scripts/{name}")
async def get_script(name: str):
    try:
        return {"script": load_script(SCRIPTS_DIR, name)}
    except FileNotFoundError:
        raise HTTPException(404, f"Script '{name}' not found")
    except Exception as e:
        raise HTTPException(400, str(e))

@app.put("/api/scripts/{name}")
async def put_script(name: str, data: dict):
    commands = data.get("commands", [])
    try:
        save_script(SCRIPTS_DIR, name, commands)
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(400, str(e))

@app.delete("/api/scripts/{name}")
async def delete_script_route(name: str):
    try:
        delete_script(SCRIPTS_DIR, name)
        return {"ok": True}
    except FileNotFoundError:
        raise HTTPException(404, f"Script '{name}' not found")

@app.post("/api/scripts/{name}/run")
async def run_script(name: str):
    if not _script_engine:
        raise HTTPException(503, "Script engine not initialized")
    try:
        commands = load_script(SCRIPTS_DIR, name)
    except FileNotFoundError:
        raise HTTPException(404, f"Script '{name}' not found")
    except Exception as e:
        raise HTTPException(400, str(e))
    async def _run():
        try:
            await _script_engine.run(commands)
        except ScriptError as e:
            with state_lock:
                state.last_error = str(e)
    task = asyncio.create_task(_run())
    if not hasattr(app, "_bg_tasks"):
        app._bg_tasks = set()
    app._bg_tasks.add(task)
    task.add_done_callback(app._bg_tasks.discard)
    return {"ok": True, "script": name}

@app.post("/api/scripts/stop")
async def stop_script():
    if _script_engine:
        _script_engine.stop()
    return {"ok": True}

# ── Trackers ────────────────────────────────────────────────────
@app.get("/api/trackers")
async def get_trackers():
    return {"trackers": _tracker_engine.as_dict()}

@app.put("/api/trackers")
async def put_trackers(data: dict):
    trackers = data.get("trackers", [])
    try:
        parsed = [ChannelTracker.from_dict(t) for t in trackers]
    except Exception as e:
        raise HTTPException(400, f"Invalid tracker data: {e}")
    _tracker_engine.load_dict(trackers)
    try:
        _save_trackers()
    except Exception as e:
        print(f"[trackers] save error: {e}")
    return {"ok": True}

@app.post("/api/trackers/{name}/reset")
async def reset_tracker(name: str):
    t = _tracker_engine.get_tracker(name)
    if not t:
        raise HTTPException(404, f"Tracker '{name}' not found")
    t.reset_state()
    return {"ok": True}

@app.get("/api/trackers/{name}/history")
async def tracker_history(name: str, max_len: int = Query(200)):
    hist, edges = _tracker_engine.intensity_history(name, max_len)
    return {"history": hist, "edges": edges}

# ── Recording / Screenshot ──────────────────────────────────────
RECORDINGS_DIR = ROOT / "recordings"

@app.post("/api/record/start")
async def record_start(data: dict = None):
    data = data or {}
    frame = get_latest_frame()
    if frame is None:
        raise HTTPException(503, "No camera frame available")
    if state.recording:
        raise HTTPException(409, "Already recording")
    h, w = frame.shape[:2]
    RECORDINGS_DIR.mkdir(exist_ok=True)
    # Trust boundary: only a filename, forced under recordings/
    raw = str(data.get("save_location") or "").strip()
    name = Path(raw).name if raw else f"rec_{int(time.time())}.mkv"
    if not name.endswith(".mkv"):
        name = str(Path(name).with_suffix(".mkv"))
    fps = max(1, int(data.get("target_fps") or 30))
    bit_depth = 12 if int(data.get("bit_depth") or 8) == 12 else 8
    compress = bool(data.get("compress"))
    # Source selection (Qt spec):
    #  8-bit: filtered frame (pipeline applied). compress→hevc_nvenc, else FFV1 lossless.
    #  12-bit+compress+clahe: clahe already applied in pipeline → 8-bit nvenc.
    #  12-bit+compress w/o clahe: try 16-bit → p010le nvenc, fallback bit-shift 8-bit.
    #  12-bit raw: gray16le FFV1 lossless.
    path = str(RECORDINGS_DIR / name)
    def _start_rec(is16, comp, nvenc12=False, encoder="nvenc"):
        _video_saver.rec_mode = "gray16" if is16 else "gray8"
        _video_saver.start(path, fps=fps, width=w, height=h,
                           is_16bit=is16, compress=comp, nvenc12=nvenc12, encoder=encoder)
    async def _start_with_fallback(is16, nvenc12):
        """nvenc → x264 software → (if 16-bit input) drop to 8-bit first."""
        _start_rec(is16, True, nvenc12=nvenc12)
        await asyncio.sleep(0.6)
        if _video_saver.process and _video_saver.process.poll() is None:
            return
        print("[record] nvenc unavailable, falling back to software x264")
        _start_rec(is16, True, encoder="x264")
        await asyncio.sleep(0.6)
        if _video_saver.process and _video_saver.process.poll() is None:
            return
        if is16:
            print("[record] 16-bit encode failed, falling back to 8-bit x264")
            await _start_with_fallback(False, False)
    if not compress:
        _start_rec(bit_depth == 12, False)   # raw: FFV1 lossless (8 or 16-bit)
    elif bit_depth == 12 and _clahe_active():
        # spec: clahe + 12-bit + compress → clahe (in pipeline) then bit-shift to 8
        await _start_with_fallback(False, False)
    elif bit_depth == 12:
        await _start_with_fallback(True, True)
    else:
        await _start_with_fallback(False, False)
    with state_lock:
        state.recording = True
        state.record_progress = 0.0
    # Per-frame CSV data recording alongside the video (Qt parity)
    global _datalogger
    csv_path = str(Path(path).with_suffix(".csv"))
    _datalogger = DataLogger(csv_path, _stage, _filter_pipeline, _tracker_engine, state, state_lock)
    bus.on("frame", _datalogger.on_frame)
    if _session_logger:
        _session_logger.log_event("record_start", {"path": path, "size": f"{w}x{h}",
                                                   "bit_depth": bit_depth, "compress": compress})
    return {"ok": True, "path": path, "csv": csv_path, "bit_depth": bit_depth, "compress": compress}


def _clahe_active() -> bool:
    f = _filter_pipeline.get("clahe")
    return bool(f and f["enabled"])

@app.post("/api/record/stop")
async def record_stop():
    if not state.recording:
        return {"ok": True, "frames": 0}
    _video_saver.stop()
    frames = _video_saver.written_count
    with state_lock:
        state.recording = False
    global _datalogger
    if _datalogger:
        try:
            bus.off("frame", _datalogger.on_frame)
            _datalogger.close()
        except Exception as e:
            print(f"[datalogger] close error: {e}")
        print(f"[datalogger] saved {_datalogger._frame_n} rows")
        _datalogger = None
    if _session_logger:
        _session_logger.log_event("record_stop", {"frames": frames})
    return {"ok": True, "frames": frames}

@app.get("/api/screenshot")
async def screenshot():
    frame = get_latest_frame()
    if frame is None:
        raise HTTPException(503, "No camera frame available")
    ret, jpg = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    if not ret:
        raise HTTPException(500, "Encode failed")
    return Response(content=jpg.tobytes(), media_type="image/jpeg")

@app.get("/api/watchdog")
async def get_watchdog():
    return {"watchdog": _watchdog.as_dict()}

# ── MJPEG Stream ────────────────────────────────────────────────
_frame_stream_queues: dict[str, asyncio.Queue] = {}
_frame_stream_lock = threading.Lock()

@app.get("/stream.mjpeg")
async def stream_mjpeg():
    import queue as _queue
    import uuid
    client_id = str(uuid.uuid4())
    q: _queue.Queue = _queue.Queue(maxsize=30)
    with _frame_stream_lock:
        _frame_stream_queues[client_id] = q

    def forward(frame_bgr):
        import cv2
        h, w = frame_bgr.shape[:2]
        scale = min(960 / w, 600 / h, 1.0)
        if scale < 1.0:
            new_w, new_h = int(w * scale), int(h * scale)
            display = cv2.resize(frame_bgr, (new_w, new_h), interpolation=cv2.INTER_NEAREST)
        else:
            display = frame_bgr
        ret, jpg = cv2.imencode(".jpg", display, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
        if not ret:
            return
        try:
            q.put_nowait(jpg.tobytes())
        except _queue.Full:
            pass

    async def _gen():
        # Register/unregister inside the generator: a finally around the
        # StreamingResponse *return* runs before the response is consumed.
        bus.on("frame", forward)
        loop = asyncio.get_running_loop()
        stale = 0
        try:
            while True:
                try:
                    jpg = await loop.run_in_executor(None, q.get, True, 5.0)
                    stale = 0
                except _queue.Empty:
                    # No camera signal → placeholder image (Qt dog.jpg parity)
                    jpg = _make_placeholder()
                    stale += 1
                    if stale > 60:
                        break
                yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n")
        finally:
            bus.off("frame", forward)
            with _frame_stream_lock:
                _frame_stream_queues.pop(client_id, None)

    return StreamingResponse(_gen(), media_type="multipart/x-mixed-replace; boundary=frame")


def _make_placeholder() -> bytes:
    """Dog placeholder with NO CAMERA banner (Qt parity), cached."""
    import cv2
    if not hasattr(_make_placeholder, "_jpg"):
        img = cv2.imread(str(static_dir / "dog.jpg"))
        if img is None:
            import numpy as _np
            img = _np.full((600, 960, 3), 30, dtype=_np.uint8)
        h, w = img.shape[:2]
        scale = max(960 / w, 600 / h)
        img = cv2.resize(img, (int(w * scale), int(h * scale)))
        y0 = (img.shape[0] - 600) // 2
        x0 = (img.shape[1] - 960) // 2
        img = img[y0:y0 + 600, x0:x0 + 960]
        cv2.rectangle(img, (0, 250), (960, 350), (0, 0, 0), -1)
        cv2.putText(img, "NO CAMERA SIGNAL", (240, 315),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.4, (255, 255, 255), 3)
        ret, jpg = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        _make_placeholder._jpg = jpg.tobytes() if ret else b""
    return _make_placeholder._jpg

# ── WebSocket ───────────────────────────────────────────────────
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    frame_q: asyncio.Queue = asyncio.Queue(maxsize=10)
    register_frame_queue(frame_q)

    async def push_state():
        while True:
            await asyncio.sleep(0.1)
            try:
                with state_lock:
                    payload = state.to_json()
                await ws.send_json(json.loads(payload))
            except Exception:
                return

    async def push_frames():
        while True:
            jpg = await frame_q.get()
            try:
                await ws.send_bytes(jpg)
            except Exception:
                return

    state_task = asyncio.create_task(push_state())
    frame_task = asyncio.create_task(push_frames())

    try:
        while True:
            msg = await ws.receive_json()
            cmd = msg.get("command")
            if cmd == "set_pressure":
                idx, val = msg.get("idx", 0), msg.get("value", 0)
                if _pump:
                    _pump.set_pressure(idx, val)
                    with state_lock:
                        state.pump_setpoints[idx] = val
            elif cmd == "zero_pump":
                if _pump:
                    _pump.zero(msg.get("idx", 0))
            elif cmd == "move_abs":
                if _stage:
                    _stage.move_abs(msg.get("axis", "x"), msg.get("value", 0))
            elif cmd == "move_rel":
                if _stage:
                    _stage.move_rel(msg.get("axis", "x"), msg.get("delta", 0))
            elif cmd == "stage_jog":
                # keyboard jog: {axis, delta} using current stepsize (Qt WASD)
                if _stage:
                    axis = msg.get("axis", "x")
                    delta = float(msg.get("delta", 0))
                    if axis in ("x", "y", "z") and delta:
                        s = _stage.settings.get(axis, {}) if hasattr(_stage, "settings") else {}
                        step = s.get("stepsize", 100) if s else 100
                        _stage.move_rel(axis, delta * step)
            elif cmd == "stage_zero":
                if _stage:
                    ax = msg.get("axis") or None
                    if ax in ("x", "y", "z", None):
                        _stage.zero(ax)
            elif cmd == "run_script":
                name = msg.get("name", "")
                if _script_engine and name:
                    try:
                        commands = load_script(SCRIPTS_DIR, name)
                        task = asyncio.create_task(_script_engine.run(commands))
                        if not hasattr(app, "_bg_tasks"):
                            app._bg_tasks = set()
                        app._bg_tasks.add(task)
                        task.add_done_callback(app._bg_tasks.discard)
                    except Exception as e:
                        with state_lock:
                            state.last_error = str(e)
            elif cmd == "stop_script":
                if _script_engine:
                    _script_engine.stop()
    except WebSocketDisconnect:
        pass
    finally:
        state_task.cancel()
        frame_task.cancel()
        unregister_frame_queue(frame_q)

# ── Background state updater ────────────────────────────────────
async def _update_device_state():
    while True:
        await asyncio.sleep(0.1)
        if _pump:
            with state_lock:
                for i in range(_pump.num_channels):
                    state.pump_pressures[i] = _pump.get_pressure(i)
                if hasattr(_pump, "setpoints"):
                    for i in range(len(_pump.setpoints)):
                        state.pump_setpoints[i] = _pump.setpoints[i]
                elif hasattr(_pump, "setpoint_pressures"):
                    for i in range(len(_pump.setpoint_pressures)):
                        state.pump_setpoints[i] = _pump.setpoint_pressures[i]
        if _stage:
            with state_lock:
                x, y, z = _stage.get_position()
                state.stage_x, state.stage_y, state.stage_z = x, y, z
        _watchdog.heartbeat("pumps")
        _watchdog.heartbeat("stage")
        with state_lock:
            state.watchdog = _watchdog.as_dict()

async def _frame_worker():
    """Watchdog/progress only. Tracker processing + recording happen in
    _on_frame_produced, driven by the camera thread at full frame rate."""
    import time
    try:
        while True:
            await asyncio.sleep(0.5)
            if state.recording:
                with state_lock:
                    state.record_progress = float(_video_saver.written_count)
            _watchdog.heartbeat("camera")
            state.worker_ticks += 1
    except asyncio.CancelledError:
        raise


def _on_frame_produced(frame):
    """Runs on the camera/sim producer thread for EVERY frame (Qt parity:
    processing at capture rate, UI decoupled)."""
    try:
        state.worker_ticks += 1
        if state.recording:
            gray = _frame_to_record_gray(frame)
            if gray is not None:
                state.worker_rec_attempts += 1
                _video_saver.write_frame(gray)
        if _tracker_engine.has_active():
            results = _tracker_engine.process(frame)
            for r in results:
                if r.edge_event:
                    _main_loop.call_soon_threadsafe(
                        lambda result=r: asyncio.create_task(_handle_edge_event(result)))
    except Exception:
        import traceback; traceback.print_exc()


def _frame_to_record_gray(frame):
    """Select recording source per current recording mode."""
    import cv2
    mode = getattr(_video_saver, "rec_mode", "gray8")
    if mode == "gray8":
        return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    raw = get_raw16_frame()
    if raw is None:
        return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    return cv2.cvtColor(raw, cv2.COLOR_BGR2GRAY)  # 16-bit gray

async def _handle_edge_event(result):
    """Run enabled script actions without blocking the UI/event loop."""
    tracker = _tracker_engine.get_tracker(result.tracker_name)
    if not tracker:
        return
    for action in tracker.actions:
        if not action.enabled or action.edge != result.edge_event:
            continue
        tracker.last_action = f"{result.edge_event}:{action.target}:{action.command}"
        if action.target == "script":
            try:
                if _script_engine.running:
                    continue
                commands = await asyncio.to_thread(_load_script_cached, action.command)
                task = asyncio.create_task(_script_engine.run(commands))
                if not hasattr(app, "_bg_tasks"):
                    app._bg_tasks = set()
                app._bg_tasks.add(task)
                task.add_done_callback(app._bg_tasks.discard)
                if _session_logger:
                    await asyncio.to_thread(
                        _session_logger.log_event, "tracker_edge", {
                            "tracker": result.tracker_name, "edge": result.edge_event,
                            "script": action.command})
            except Exception as e:
                print(f"[trackers] edge action error: {e}")

@app.on_event("startup")
async def _start_bg_tasks():
    if not hasattr(app, "_bg_tasks"):
        app._bg_tasks = set()
    async def _guarded(name, coro):
        try:
            await coro
            print(f"[bg] {name} exited normally")
        except asyncio.CancelledError:
            print(f"[bg] {name} cancelled")
            raise
        except Exception:
            import traceback; traceback.print_exc()
            print(f"[bg] {name} crashed")
    for name, coro in (("device_state", _update_device_state()), ("frame_worker", _frame_worker())):
        task = asyncio.create_task(_guarded(name, coro), name=name)
        app._bg_tasks.add(task)
        task.add_done_callback(app._bg_tasks.discard)
    global _main_loop
    _main_loop = asyncio.get_running_loop()
    bus.on("frame", _on_frame_produced)