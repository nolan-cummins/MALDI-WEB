"""FastAPI application: routes, WebSocket, device orchestration."""
from __future__ import annotations
import json, time, asyncio, threading, re
from pathlib import Path
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Query
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse, Response, JSONResponse
import cv2

from .state import (state, state_lock, bus, register_frame_queue, unregister_frame_queue,
                    broadcast_frame, get_raw16_frame, register_frame_consumer,
                    unregister_frame_consumer)

from .filters import FilterPipeline, get_pipeline
from .pumps import create_pump_controller
from .stage import create_stage_controller
from .scripts import ScriptEngine, list_scripts, load_script, save_script, delete_script, ScriptError
from .trackers import TrackerEngine, ChannelTracker
from .datalogger import DataLogger
from .video import (VideoSaver, build_command, default_encoder_settings,
                   _validate, ENCODERS, NVENC_PRESETS, NVENC_TUNES,
                   RATE_CONTROLS, MULTIPASS, BIT_DEPTHS)
from .watchdog import DeviceWatchdog, DeviceState
from .session_logger import SessionLogger
from .state import get_latest_frame, peek_latest_frame, get_display_snapshot
from .commands import CommandError, execute_hardware_command, parse_console_input, registry_payload, validate_script
from .logging_bus import log_clear, log_event, log_history

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
RECORDINGS_DIR = ROOT / "recordings"
app = FastAPI(title="MALDI-WEB", version="0.1.0")
static_dir = ROOT / "static"
static_dir.mkdir(exist_ok=True)


class NoCacheStatic(StaticFiles):
    """Static files that are never cached by the browser.

    This is a single-user lab instrument whose frontend is edited in place and
    reloaded constantly. Starlette's default response carries no Cache-Control,
    so browsers fall back to heuristic caching keyed off Last-Modified and can
    keep serving a stale app.js after a fix lands. That produces two bad
    outcomes: the operator reloads and sees the old UI with no obvious reason,
    and automated checks measure code that is no longer on disk. Forcing
    no-store costs nothing here (assets are local and tiny) and makes a reload
    always mean "the code I just wrote".
    """

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response


app.mount("/static", NoCacheStatic(directory=str(static_dir)), name="static")

# P4: structured error for anything unhandled
@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc):
    return JSONResponse(status_code=500, content={"detail": f"Internal error: {exc}"})

# Device globals
_camera_thread: threading.Thread | None = None
_pump: any = None
_datalogger: DataLogger | None = None
_stage: any = None
_script_engine: ScriptEngine | None = None
_filter_pipeline = get_pipeline()  # singleton shared with camera/sim producers
_tracker_engine = TrackerEngine()
# P21: a recording is two independent outputs fed from one producer. They have
# separate spools, so a slow processed encode cannot stall the raw file.
_raw_saver: VideoSaver | None = None
_proc_saver: VideoSaver | None = None
_record_session: Path | None = None
_record_meta: dict = {}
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
            cfg = json.load(f)
        for legacy in ("sim", "sim_source", "sim_clip"):
            cfg.pop(legacy, None)
        return cfg
    except Exception:
        return {}

def _deep_merge(base: dict, patch: dict) -> dict:
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base

def _save_config(cfg: dict):
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    tmp.replace(CONFIG_PATH)

def _apply_startup_defaults(cfg: dict) -> None:
    """Push the saved startup defaults for the non-camera panes into the live app.

    Camera defaults were already honoured (the CameraThread is built from cfg);
    filters and stage were not, which made "Save startup default" on those panes
    a write-only setting. Applied after the devices exist so a stage command has
    somewhere to go. Every step is guarded: a stale or hand-edited config.json
    must never stop the server from booting.
    """
    filters = cfg.get("filters", {}) or {}
    saved = filters.get("filters") or {}
    for name, spec in saved.items():
        try:
            _filter_pipeline.set(name, bool(spec.get("enabled")), spec.get("params") or {})
        except (KeyError, TypeError, ValueError) as e:
            log_event("SYSTEM", f"startup default for filter {name} ignored: {e}")
    for axis, spec in (cfg.get("stage", {}) or {}).items():
        if axis not in ("x", "y", "z") or not isinstance(spec, dict):
            continue
        # config.json calls it "step"; the command/API call it "stepsize".
        stepsize = spec.get("step", spec.get("stepsize"))
        try:
            execute_hardware_command({"set_stage": {
                "axis": axis, "speed": spec.get("speed"), "accel": spec.get("accel"),
                "stepsize": stepsize}}, _pump, _stage)
        except CommandError as e:
            log_event("SYSTEM", f"startup default for stage {axis} ignored: {e}")


# ── Startup / Shutdown ──────────────────────────────────────────
def _device_label(obj) -> str:
    return "connected" if obj is not None else "unavailable"


def _start_all_devices(cfg: dict | None = None):
    """Re-create real camera, pump, stage, and script engine from defaults."""
    global _camera_thread, _pump, _stage, _script_engine
    cfg = cfg if cfg is not None else _load_config()
    _stop_camera_sources()
    for device in (_pump, _stage):
        if device is not None and hasattr(device, "close"):
            device.close()
    camera_cfg = cfg.get("camera", {})
    from .camera import CameraThread
    _camera_thread = CameraThread(
        exposure=camera_cfg.get("exposure", 100), gain=camera_cfg.get("gain", 0),
        width=camera_cfg.get("width", 1936), height=camera_cfg.get("height", 1216))
    _camera_thread.start()
    _pump = create_pump_controller()
    _stage = create_stage_controller()
    _script_engine = ScriptEngine(_pump, _stage)
    with state_lock:
        state.devices.camera = "connecting"
        state.devices.pumps = _device_label(_pump)
        state.devices.stage = _device_label(_stage)
        state.source_type = "live"
        state.source_path = None
        state.pump_pressures = [None, None]
        state.stage_x = state.stage_y = state.stage_z = None
        state.last_error = ""
    log_event("SYSTEM", f"Devices requested: pumps={state.devices.pumps}, stage={state.devices.stage}")


@app.on_event("startup")
async def startup():
    cfg = _load_config()
    _start_all_devices(cfg)
    _apply_startup_defaults(cfg)
    global _session_logger
    _session_logger = SessionLogger(log_dir=str(ROOT / "logs"))
    _watchdog.register_device("camera", expected_hz=30.0, on_state_change=_on_device_state)
    _watchdog.register_device("pumps", expected_hz=5.0, on_state_change=_on_device_state)
    _watchdog.register_device("stage", expected_hz=5.0, on_state_change=_on_device_state)
    _watchdog.start_monitoring()
    _load_trackers()
    _roi_restore()          # P20: the ROI survives a restart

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
    path = ROOT / "trackers.json"
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w") as f:
        json.dump(_tracker_engine.as_dict(), f, indent=2)
    tmp.replace(path)

@app.on_event("shutdown")
async def shutdown():
    if _camera_thread:
        _camera_thread.stop()
    if hasattr(_pump, "close"):
        _pump.close()
    if hasattr(_stage, "close"):
        _stage.close()
    if _script_engine:
        _script_engine.stop()
    if state.recording or state.record_draining:
        for saver in (_raw_saver, _proc_saver):
            if saver is not None:
                saver.stop()
        with state_lock:
            state.recording = False
            state.record_draining = False
    _watchdog.stop_monitoring()

# ── Page routes ─────────────────────────────────────────────────
_ASSET_RE = re.compile(r'(?P<attr>\b(?:src|href)=")/static/(?P<name>[^"?]+)')


def _asset_token() -> str:
    """Version string derived from asset mtimes, used to bust stale caches."""
    newest = 0.0
    for path in static_dir.glob("*"):
        if path.is_file():
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                pass
    return str(int(newest))


@app.get("/")
async def index():
    """Serve index.html with cache-busted asset URLs.

    Cache headers alone cannot rescue a browser that already holds a stale
    copy of app.js, and that browser will then silently run code that no longer
    exists on disk. Appending the newest asset mtime to every /static reference
    makes the URL change the moment any asset changes, so a reload always
    pulls the current files without the operator thinking about it.
    """
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    token = _asset_token()
    html = _ASSET_RE.sub(lambda m: f'{m.group("attr")}/static/{m.group("name")}?v={token}', html)
    return Response(content=html, media_type="text/html",
                    headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})

# ── Config ──────────────────────────────────────────────────────
@app.get("/api/config")
async def get_config():
    return _load_config()

@app.post("/api/config")
async def post_config(data: dict):
    def write():
        cfg = _deep_merge(_load_config(), data)
        _save_config(cfg)
    await asyncio.to_thread(write)
    return {"ok": True}

# ── State ───────────────────────────────────────────────────────
@app.get("/api/state")
async def get_state():
    with state_lock:
        return json.loads(state.to_json())

# ── Pumps ───────────────────────────────────────────────────────
@app.post("/api/pumps/{idx}/pressure")
async def set_pressure(idx: int, value: float = Query(...)):
    if idx < 0:
        raise HTTPException(400, "Invalid channel index")
    execute_hardware_command({"set_pressure": {"channel": idx + 1, "pressure": value}}, _pump, _stage)
    return {"ok": True, "hardware_sent": _pump is not None}

@app.post("/api/pumps/{idx}/apply")
async def apply_pump(idx: int, value: float = Query(...)):
    """Alias of set_pressure mirroring the Qt 'Apply Pressure' button."""
    return await set_pressure(idx, value)

@app.post("/api/pumps/{idx}/zero")
async def zero_pump(idx: int):
    if idx < 0: raise HTTPException(400, "Invalid channel index")
    execute_hardware_command({"zero_pressure": {"channel": idx + 1}}, _pump, _stage)
    return {"ok": True, "hardware_sent": _pump is not None}

@app.post("/api/pumps/{idx}/calibrate")
async def calibrate_pump(idx: int):
    if not _pump:
        raise HTTPException(503, "Pumps not initialized")
    _pump.calibrate(idx)
    return {"ok": True}

@app.get("/api/pumps")
async def get_pumps():
    if not _pump:
        return {"pressures": [None, None], "num_channels": 2, "ranges": [[0, 1000], [0, 1000]]}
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
        with state_lock:
            desired = {axis: getattr(state, f"stage_desired_{axis}") for axis in ("x", "y", "z")}
            settings = state.stage_settings
        return {"x": None, "y": None, "z": None, "desired": desired, "settings": settings}
    x, y, z = _stage.get_position()
    with state_lock:
        state.stage_x, state.stage_y, state.stage_z = x, y, z
        desired = {axis: getattr(state, f"stage_desired_{axis}") for axis in ("x", "y", "z")}
        settings = state.stage_settings
    return {"x": x, "y": y, "z": z, "desired": desired, "settings": settings}

@app.post("/api/stage/move_abs")
async def stage_move_abs(axis: str = Query(...), value: float = Query(...)):
    if axis not in ("x", "y", "z"): raise HTTPException(400, "Axis must be x, y, or z")
    execute_hardware_command({"move_abs": {"axis": axis, "distance": value}}, _pump, _stage)
    return {"ok": True, "hardware_sent": _stage is not None}

@app.post("/api/stage/move_rel")
async def stage_move_rel(axis: str = Query(...), delta: float = Query(...)):
    if axis not in ("x", "y", "z"): raise HTTPException(400, "Axis must be x, y, or z")
    execute_hardware_command({"move_rel": {"axis": axis, "distance": delta}}, _pump, _stage)
    return {"ok": True, "hardware_sent": _stage is not None}

@app.post("/api/stage/zero")
async def stage_zero(axis: str = Query(None)):
    value = axis or "all"
    if value not in ("x", "y", "z", "all"): raise HTTPException(400, "Axis must be x, y, z, or all")
    execute_hardware_command({"stage_zero": {"axis": value}}, _pump, _stage)
    return {"ok": True, "axis": value, "hardware_sent": _stage is not None}

@app.post("/api/stage/stop")
async def stage_stop(axis: str = Query(None)):
    """Halt motion. Sends the firmware's own stop command, not a speed of 0.

    P24: this is a real STOP the controller acts on (it aborts the planned move),
    which is not the same as commanding speed 0 — that just commands a slow
    approach and leaves the step queue running. There was previously no way to
    stop all axes at once; every control was per-axis.
    """
    value = axis or "all"
    if value not in ("x", "y", "z", "all"): raise HTTPException(400, "Axis must be x, y, z, or all")
    axes = ["x", "y", "z"] if value == "all" else [value]
    if _stage is not None:
        for ax in axes:
            try: _stage.jog_stop(ax)
            except Exception as e: raise HTTPException(500, f"Stop failed: {e}")
    return {"ok": True, "axis": value, "stopped": axes, "hardware_sent": _stage is not None}

@app.post("/api/stage/settings")
async def stage_settings(data: dict):
    """Update desired per-axis motion settings; send to hardware when present."""
    axis = data.get("axis", "")
    if axis not in ("x", "y", "z"):
        raise HTTPException(400, "Axis must be x, y, or z")
    # P24: only send the keys the caller actually supplied. This handler used to
    # forward speed/accel/stepsize unconditionally, so a partial update arrived
    # as `stepsize: null`, set_stage rejected it, and the endpoint answered 400
    # "stepsize must be a finite number". Nothing in the UI hit it before because
    # the per-axis Apply button always sent all three; "Apply to all" sends only
    # speed and accel, so it failed. A PATCH-style endpoint must not require the
    # fields it was not asked to change.
    payload = {"axis": axis}
    for key in ("speed", "accel", "stepsize"):
        if data.get(key) is not None:
            payload[key] = data[key]
    try:
        execute_hardware_command({"set_stage": payload}, _pump, _stage)
    except Exception as e:
        raise HTTPException(400, f"Stage settings failed: {e}")
    with state_lock: settings = dict(state.stage_settings.get(axis, {}))
    return {"ok": True, "settings": settings, "hardware_sent": _stage is not None}

# ── Camera ──────────────────────────────────────────────────────
def _stop_camera_sources():
    global _camera_thread
    if _camera_thread:
        _camera_thread.stop()
        _camera_thread = None
    with state_lock:
        state.devices.camera = "stopped"
        # Every field below is owned by the *source* that is going away. Leaving
        # them set makes the API report the previous clip's frame counter and
        # frame rate after a source switch (e.g. video -> live camera with no
        # camera attached), which the UI then renders as a live FPS reading.
        # Each new source repopulates what applies to it; anything it does not
        # set stays 0, which is the honest "no measurement" value.
        state.source_type = "unavailable"
        state.source_path = None
        state.source_token += 1
        state.video_paused = False
        state.video_frame = 0
        state.video_total_frames = 0
        state.video_duration = 0.0
        state.fps = 0.0
        state.fps_nominal = 0.0
        state.fps_measured = 0.0


def _start_configured_source():
    """Start the live camera source using saved startup defaults."""
    global _camera_thread
    cfg = _load_config().get("camera", {})
    from .camera import CameraThread
    _camera_thread = CameraThread(
        exposure=cfg.get("exposure", 100), gain=cfg.get("gain", 0),
        width=cfg.get("width", 1936), height=cfg.get("height", 1216))
    _camera_thread.start()
    with state_lock: state.source_type = "live"


@app.get("/api/recordings")
async def list_recordings():
    """List loadable video files under recordings/ (for test playback)."""
    RECORDINGS_DIR.mkdir(exist_ok=True)
    exts = {".mkv", ".mp4", ".avi", ".mov"}
    return sorted(str(p.relative_to(ROOT)) for p in RECORDINGS_DIR.iterdir()
                  if p.is_file() and p.suffix.lower() in exts)


@app.post("/api/camera/start")
async def camera_start(filepath: str = Query(None)):
    global _camera_thread
    _stop_camera_sources()
    if filepath:
        candidate = (ROOT / filepath).resolve() if not Path(filepath).is_absolute() else Path(filepath).resolve()
        try:
            candidate.relative_to(RECORDINGS_DIR.resolve())
        except ValueError:
            raise HTTPException(400, "Recordings must be loaded from the recordings directory")
        if not candidate.is_file():
            raise HTTPException(404, "Recording not found")
        from .camera import VideoLoader
        _camera_thread = VideoLoader(str(candidate))
        _camera_thread.start()
        with state_lock: state.last_error = ""
        log_event("CAMERA", f"Loaded video {candidate.name}")
    else:
        _start_configured_source()
    return {"ok": True, "source": filepath or "live"}


@app.post("/api/video/pause")
async def video_pause():
    if _camera_thread is None or not hasattr(_camera_thread, "pause"):
        raise HTTPException(409, "No video source is active")
    _camera_thread.pause(); return {"ok": True, "paused": True}


@app.post("/api/video/resume")
async def video_resume():
    if _camera_thread is None or not hasattr(_camera_thread, "resume"):
        raise HTTPException(409, "No video source is active")
    _camera_thread.resume(); return {"ok": True, "paused": False}


@app.post("/api/video/restart")
async def video_restart():
    if _camera_thread is None or not hasattr(_camera_thread, "restart"):
        raise HTTPException(409, "No video source is active")
    _camera_thread.restart(); return {"ok": True}


@app.post("/api/video/speed")
async def video_speed(data: dict):
    """Playback rate for a video source. No-op-shaped 409 on a live camera."""
    if _camera_thread is None or not hasattr(_camera_thread, "set_speed"):
        raise HTTPException(409, "No video source is active")
    try:
        rate = _camera_thread.set_speed(data.get("rate", 1.0))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "rate": rate}


@app.post("/api/camera/stop")
async def camera_stop():
    _stop_camera_sources()
    return {"ok": True}


@app.post("/api/camera/live")
async def camera_live():
    _stop_camera_sources()
    _start_configured_source()
    return {"ok": True, "source": "live"}


@app.post("/api/system/restart-camera")
async def restart_camera():
    """Hot-swap ALL devices with current saved config (Restart button)."""
    _start_all_devices()
    return {"ok": True, "source": type(_camera_thread).__name__ if _camera_thread else "none"}


@app.post("/api/system/apply-config")
async def apply_config(data: dict):
    """Apply a config dict immediately (test before Save): rebuilds camera,
    pumps, stage; does NOT write config.json. Empty body = saved config.
    Partial dicts are merged over the saved config."""
    base = _deep_merge(_load_config(), data or {})
    _start_all_devices(base)
    return {"ok": True, "source": type(_camera_thread).__name__ if _camera_thread else "none",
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
    _start_all_devices()
    return {"ok": True, "cameras": found}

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
    cam = _camera_thread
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
            "order": _filter_pipeline.order,
            # What cv2.THRESH_OTSU last chose, so the Threshold card can offer
            # "use 137" instead of the operator eyeballing the histogram.
            "otsu_value": _filter_pipeline.otsu_value}

@app.post("/api/filters/order")
async def set_filter_order(order: list[str]):
    _filter_pipeline.set_order(order)
    return {"ok": True, "order": _filter_pipeline.order}

@app.post("/api/filters/set")
async def set_filter(data: dict):
    """{name, enabled, params, scope} — enable/disable + live params + scope."""
    try:
        _filter_pipeline.set(data.get("name", ""), bool(data.get("enabled")),
                             data.get("params") or {}, data.get("scope"))
    except KeyError as e:
        raise HTTPException(400, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    f = _filter_pipeline.get(data.get("name", ""))
    return {"ok": True, "filter": {k: f[k] for k in ("name", "enabled", "params", "scope")}}

# ── Histogram ROI (Qt pre-processing parity) ────────────────────
_histogram_roi: list | None = None  # [x1, y1, x2, y2] in frame px

def _roi_restore():
    """Re-apply a persisted ROI at startup.

    P20: the ROI was a module global only, so it vanished on every server
    restart. That was survivable when three filters quietly fell back to global;
    now that every filter has an explicit scope switch, an ROI that vanishes
    makes nine switches inert with no indication why. Persisted in config.json
    alongside the other operator choices.
    """
    global _histogram_roi
    roi = _load_config().get("histogram_roi")
    if not (isinstance(roi, list) and len(roi) == 4):
        return
    try:
        x1, y1, x2, y2 = (int(v) for v in roi)
    except Exception:
        return
    if x2 - x1 < 4 or y2 - y1 < 4:
        return
    _histogram_roi = [x1, y1, x2, y2]
    get_pipeline().roi = tuple(_histogram_roi)

@app.post("/api/histogram/roi")
async def set_histogram_roi(data: dict):
    global _histogram_roi
    roi = data.get("roi")
    cfg = _load_config()
    if roi is None:
        _histogram_roi = None
        get_pipeline().roi = None
        cfg["histogram_roi"] = None
        _save_config(cfg)
        return {"ok": True, "roi": None}
    try:
        x1, y1, x2, y2 = (int(v) for v in roi)
    except Exception:
        raise HTTPException(400, "roi must be [x1,y1,x2,y2]")
    if x2 - x1 < 4 or y2 - y1 < 4:
        raise HTTPException(400, "ROI too small")
    _histogram_roi = [x1, y1, x2, y2]
    # Filters with scope == "roi" apply inside the ROI; everything else stays
    # global. Which is which is per-filter state, not a hardcoded set.
    get_pipeline().roi = tuple(_histogram_roi)
    cfg["histogram_roi"] = _histogram_roi
    _save_config(cfg)
    return {"ok": True, "roi": _histogram_roi}

@app.get("/api/histogram")
async def get_histogram():
    # Read-only: no defensive copy needed, and the poll runs at 30 Hz.
    frame = peek_latest_frame()
    if frame is None:
        return {"bins": [0] * 256, "roi": _histogram_roi}
    # Measure on the pre-shaping frame when one exists, so that moving the
    # mask range (or toggling log) does not redraw the distribution you are
    # using to pick that range. Same ROI, same 256 bins.
    source = _filter_pipeline.histogram_frame()
    return {"bins": _filter_pipeline.histogram(source if source is not None else frame, _histogram_roi),
            "roi": _histogram_roi}

# ── Scripts ─────────────────────────────────────────────────────
SCRIPTS_DIR = ROOT / "scripts"

@app.get("/api/scripts")
async def get_scripts():
    # Metadata only. This used to open, json-parse and validate EVERY script on
    # each call, and the list is re-fetched every time the Scripts tab is
    # opened — that read+parse of the whole folder is what the "~0.5 s to switch
    # scripts" report was measuring. The list only ever renders names; the body
    # of one script is fetched on open.
    return await asyncio.to_thread(lambda: {"scripts": list_scripts(SCRIPTS_DIR)})

@app.get("/api/scripts/{name}")
async def get_script(name: str):
    try:
        # Cached like the tracker-action path: the editor re-reads this on every
        # open, and the FUSE mount is slow enough for that to be felt. Saves and
        # deletes invalidate the entry, so the cache cannot go stale behind the
        # user's back any further than the TTL.
        return {"script": await asyncio.to_thread(_load_script_cached, name)}
    except FileNotFoundError:
        raise HTTPException(404, f"Script '{name}' not found")
    except Exception as e:
        raise HTTPException(400, str(e))

@app.put("/api/scripts/{name}")
async def put_script(name: str, data: dict):
    commands = data.get("commands", [])
    try:
        await asyncio.to_thread(save_script, SCRIPTS_DIR, name, commands)
        _script_cache[name] = (time.monotonic(), commands)
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(400, str(e))

@app.delete("/api/scripts/{name}")
async def delete_script_route(name: str):
    try:
        await asyncio.to_thread(delete_script, SCRIPTS_DIR, name)
        _script_cache.pop(name, None)
        return {"ok": True}
    except FileNotFoundError:
        raise HTTPException(404, f"Script '{name}' not found")

@app.post("/api/scripts/{name}/run")
async def run_script(name: str):
    if not _script_engine:
        raise HTTPException(503, "Script engine not initialized")
    try:
        commands = await asyncio.to_thread(load_script, SCRIPTS_DIR, name)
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
    if _script_engine: _script_engine.stop()
    return {"ok": True}

@app.get("/api/commands")
async def command_registry():
    return {"commands": registry_payload()}

@app.get("/api/logs")
async def get_logs(limit: int = Query(250)):
    return {"logs": log_history(limit)}

@app.delete("/api/logs")
async def clear_logs():
    log_clear(); return {"ok": True}

@app.post("/api/console/command")
async def console_command(data: dict):
    if not _script_engine: raise HTTPException(503, "Script engine not initialized")
    try:
        commands = parse_console_input(data.get("input", ""))
        validate_script(commands)
        await _script_engine.run(commands)
        return {"ok": True, "count": len(commands)}
    except (CommandError, json.JSONDecodeError) as exc:
        raise HTTPException(400, str(exc))
    except ScriptError as exc:
        raise HTTPException(409, str(exc))

@app.websocket("/ws/console")
async def console_ws(websocket: WebSocket):
    await websocket.accept()
    loop = asyncio.get_running_loop()
    queue = asyncio.Queue(maxsize=1000)
    def receive(entry):
        def enqueue():
            if queue.full(): queue.get_nowait()
            queue.put_nowait(entry)
        try: loop.call_soon_threadsafe(enqueue)
        except RuntimeError: pass
    bus.on("log", receive)
    try:
        for entry in log_history(250): await websocket.send_json(entry)
        while True: await websocket.send_json(await queue.get())
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        bus.off("log", receive)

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
        await asyncio.to_thread(_save_trackers)
    except Exception as e:
        print(f"[trackers] save error: {e}", flush=True)
    return {"ok": True}

@app.post("/api/trackers/{name}/reset")
async def reset_tracker(name: str):
    t = _tracker_engine.get_tracker(name)
    if not t:
        raise HTTPException(404, f"Tracker '{name}' not found")
    t.reset_state()
    return {"ok": True}

@app.post("/api/trackers/{name}/recalibrate")
async def recalibrate_tracker(name: str, snap: bool = False):
    """Re-detect the channel walls on the next frame.

    The channel is static for a run, so this is deliberately the ONLY thing that
    forces a re-detect. Threshold, edge and save changes must never move it.

    For an array the gates are re-derived from the detected channel on every
    frame, so the red gate lines always ARE the edges of the blue channel
    rectangle; the hand-drawn lines only decide where along the channel to look.

    P25: a LINE gate gets the same treatment, as an opt-in "fit to walls". It has
    no start/end pair to re-derive from, so the fit rewrites the one gate in
    place to span the walls and sit square to the flow. It is never automatic: a
    line gate is usually placed deliberately (the needle tip), and moving one
    without being asked would change what is being measured.
    """
    t = _tracker_engine.get_tracker(name)
    if not t:
        raise HTTPException(404, f"Tracker '{name}' not found")
    from .state import get_raw_frame
    raw = get_raw_frame()
    scene = None
    if raw is not None:
        scene = cv2.cvtColor(raw, cv2.COLOR_BGR2GRAY) if raw.ndim == 3 else raw
    snapped = t.snap_gates(scene) if snap else False
    t._invalidate_walls()
    if t.type == "gate":
        gate = t.gates[0] if t.gates else None
        return {"ok": True, "name": name, "snapped": snapped,
                "gate": gate.as_dict() if gate else None}
    return {"ok": True, "name": name, "snapped": snapped,
            "gates": {"start_gate": t.start_gate.as_dict(), "end_gate": t.end_gate.as_dict()}
            if snapped else None}


@app.websocket("/ws/trackers")
async def trackers_ws(websocket: WebSocket):
    """30 Hz tracker telemetry, sent as deltas.

    Each connection keeps its own cursor (samples it already holds). Sending
    the full retained window every tick was the single largest source of event
    loop CPU once several browser sessions were open, and because json.dumps
    holds the GIL it also slowed the video producer thread -- which is what
    made both the stream and the plot look sluggish at the same time.
    """
    await websocket.accept()
    cursors: dict[str, int] = {}
    sequence = 0
    try:
        while True:
            sequence += 1
            frames = _tracker_engine.telemetry(cursors)
            for frame in frames:
                cursors[frame["name"]] = frame["total"]
            await websocket.send_json({"seq": sequence, "trackers": frames})
            await asyncio.sleep(1 / 30)
    except (WebSocketDisconnect, RuntimeError):
        pass


@app.get("/api/trackers/{name}/history")
async def tracker_history(name: str, max_len: int = Query(200)):
    hist, edges = _tracker_engine.intensity_history(name, max_len)
    return {"history": hist, "edges": edges}

# ── Recording / Screenshot ──────────────────────────────────────

@app.post("/api/record/start")
async def record_start(data: dict = None):
    """Start a recording session.

    P21: each recording is its own timestamped FOLDER holding two videos —
    `raw.mkv` (unfiltered, FFV1 lossless) and `processed.mkv` (filter chain with
    the ROI drawn on). Before, everything landed loose in recordings/ under one
    operator-chosen name, so two recordings with the same name overwrote each
    other.
    """
    data = data or {}
    frame = get_latest_frame()
    if frame is None:
        raise HTTPException(503, "No camera frame available")
    if state.recording or state.record_draining:
        raise HTTPException(409, "Already recording" if state.recording
                            else "Previous recording is still encoding")
    h, w = frame.shape[:2]
    RECORDINGS_DIR.mkdir(exist_ok=True)
    # Trust boundary: only a filename, forced under recordings/. A supplied name
    # is the folder's stem and never a path.
    raw_name = str(data.get("save_location") or "").strip()
    stem = Path(raw_name).stem if raw_name else "recording"
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._") or "recording"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    session = RECORDINGS_DIR / f"{stem}_{stamp}"
    suffix = 1
    while session.exists():          # same name twice in the same second
        session = RECORDINGS_DIR / f"{stem}_{stamp}-{suffix}"
        suffix += 1
    session.mkdir(parents=True)

    # P21: recording INTO the clip being streamed freezes the view, because the
    # file being read is the file being overwritten. The session-folder layout
    # already makes that impossible (a file never lands where a clip lives),
    # but the check stays: it is cheap, and it is the difference between a clear
    # 409 and a mysteriously frozen camera.
    # state.source_path is the single source of truth for "what is streaming";
    # there is no _camera global to read.
    src = getattr(state, "source_path", None)
    if src and src not in ("0", ""):
        try:
            if Path(src).resolve() == session.resolve():
                raise HTTPException(409, "Refusing to record over the loaded clip")
        except OSError:
            pass

    fps = max(1, int(data.get("fps") or state.fps_nominal or state.fps or 30))
    bit_depth = 12 if int(data.get("bit_depth") or 8) == 12 else 8
    save_raw = bool(data.get("save_raw", True))
    draw_roi = bool(data.get("draw_roi", True))
    settings = _validate(data.get("encoder_settings") or {})
    raw_settings = dict(settings)
    # The raw file is the reference: lossless and never affected by whichever
    # encoder the operator chose for the processed one.
    raw_settings.update({"encoder": "ffv1", "bit_depth": "source"})
    is16 = bit_depth == 12 and get_raw16_frame() is not None
    spool_limit = int(data.get("spool_limit_bytes") or 0)

    global _raw_saver, _proc_saver, _record_session, _record_meta
    for old in (_raw_saver, _proc_saver):
        if old is not None:
            old.stop()
    _raw_saver = _proc_saver = None
    # The recording rate is enforced against the SOURCE index, so the camera's
    # own rate is required. state.fps_nominal is the configured capture rate;
    # fps_measured is what the camera is actually delivering, which is the one
    # that matters — recording 30 fps from a camera running at 25 would be a
    # 1.2x timing error written into every derived velocity.
    src_fps = float(getattr(state, "fps_measured", 0) or 0) or float(
        getattr(state, "fps_nominal", 0) or 0)
    started: dict = {}
    if save_raw:
        _raw_saver = VideoSaver("raw")
        _raw_saver.rec_mode = "gray16" if is16 else "gray8"
        _raw_saver.set_fps(fps, src_fps)
        if not _raw_saver.start(session / "raw.mkv", fps=fps, width=w, height=h,
                                is_16bit=is16, settings=raw_settings,
                                spool_dir=session / ".spool_raw",
                                limit_bytes=spool_limit):
            err = _raw_saver.error
            _raw_saver = None
            raise HTTPException(500, err or "raw encoder failed to start")
        started["raw"] = str(session / "raw.mkv")
    _proc_saver = VideoSaver("processed")
    _proc_saver.rec_mode = "gray8"
    _proc_saver.set_fps(fps, src_fps)
    if not _proc_saver.start(session / "processed.mkv", fps=fps, width=w, height=h,
                             is_16bit=False, settings=settings,
                             spool_dir=session / ".spool_processed",
                             limit_bytes=spool_limit):
        err = _proc_saver.error
        if _raw_saver is not None:
            await asyncio.to_thread(_raw_saver.stop)
            _raw_saver = None
        _proc_saver = None
        raise HTTPException(500, err or "processed encoder failed to start")
    started["processed"] = str(session / "processed.mkv")

    with state_lock:
        state.recording = True
        state.record_progress = 0.0
        state.record_draining = False
    # P21: per-frame CSV alongside the video, with the current self-describing
    # column names. Nothing reads these yet, so the old Qt names were habit.
    global _datalogger
    csv_path = str(session / "data.csv")
    _datalogger = DataLogger(csv_path, _stage, _filter_pipeline, _tracker_engine,
                             state, state_lock)
    bus.on("frame", _datalogger.on_frame); bus.on("command", _datalogger.on_command)
    _record_session = session
    _record_meta = {"fps": fps, "bit_depth": bit_depth, "is16": is16,
                    "draw_roi": draw_roi, "settings": settings,
                    "raw_settings": raw_settings, "size": [w, h],
                    "started": time.time(), "spool_limit_bytes": spool_limit}
    _datalogger.on_command({"type": "record_start", "session": str(session), "fps": fps,
                            "measured_fps": state.fps_measured, "bit_depth": bit_depth,
                            "raw_encoder": "ffv1",
                            "processed_encoder": settings["encoder"]})
    if _session_logger:
        await asyncio.to_thread(_session_logger.log_event, "record_start", {
            "session": str(session), "size": f"{w}x{h}", "fps": fps,
            "bit_depth": bit_depth, "processed_encoder": settings["encoder"]})
    return {"ok": True, "session": str(session), "files": started, "csv": csv_path,
            "events": _datalogger.events_path, "fps": fps, "bit_depth": bit_depth,
            "raw_saved": save_raw, "draw_roi": draw_roi,
            "encoder_settings": settings}


@app.post("/api/record/stop")
async def record_stop():
    """Stop capturing, then WAIT for the backlog to encode.

    P21: the old version closed ffmpeg's stdin the instant Stop was pressed, so
    every frame still queued was thrown away. Stop now means "this recording is
    complete", and the response is only sent once both spools have drained and
    ffmpeg has finalised the containers. `state.record_draining` is what the UI
    disables Record against, so a second session cannot start mid-write.
    """
    if not state.recording and not state.record_draining:
        return {"ok": True, "frames": 0}
    with state_lock:
        state.recording = False
        state.record_draining = True
    global _raw_saver, _proc_saver, _datalogger, _record_session, _record_meta
    savers = [s for s in (_raw_saver, _proc_saver) if s is not None]
    # `stop()` drains the spool, then closes stdin and waits for ffmpeg. It is
    # blocking (seconds to minutes of backlog), so it runs off the event loop.
    for s in savers:
        await asyncio.to_thread(s.stop)
    # Counters are read AFTER the drain, not before. Reading them first reported
    # a `captured` figure taken while the queue still held frames, so the
    # response claimed fewer frames were captured than were actually written —
    # the manifest and the API response disagreed with the files on disk, and a
    # recording that lost nothing was reported as lossy.
    stats = {s.name: s.stats() for s in savers}
    frames = max([st.get("captured", 0) for st in stats.values()] or [0])
    # Now that ffmpeg has exited, the frame-index sidecars are safe to write:
    # doing it inside stop() would race the feeder thread still draining.
    for s in savers:
        try:
            s.write_sidecars(_record_session)
        except Exception as e:
            print(f"[record] sidecar error: {e}")
    rows = 0
    if _datalogger is not None:
        try:
            bus.off("frame", _datalogger.on_frame); bus.off("command", _datalogger.on_command)
            _datalogger.close()
            rows = _datalogger.rows_written
        except Exception as e:
            print(f"[datalogger] close error: {e}")
        _datalogger = None
    manifest = None
    if _record_session is not None:
        manifest = _write_manifest(_record_session, _record_meta, stats, rows)
    with state_lock:
        state.record_draining = False
        state.record_backlog = 0
        state.record_progress = float(frames)
    _raw_saver = _proc_saver = None
    if _session_logger:
        await asyncio.to_thread(_session_logger.log_event, "record_stop",
                                {"frames": frames, "rows": rows})
    return {"ok": True, "frames": frames, "csv_rows": rows, "outputs": stats,
            "manifest": manifest,
            "session": str(_record_session) if _record_session else None}


def _write_manifest(session, meta, stats, rows) -> str:
    """A recording that can explain itself: what was captured, how it was encoded
    as ACTUALLY used (not as requested — the old code could silently fall back to
    x264), and whether any frame was lost."""
    manifest = {
        "schema_version": 2,
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "session": str(session),
        "size": (meta or {}).get("size"),
        "fps": (meta or {}).get("fps"),
        "bit_depth": (meta or {}).get("bit_depth"),
        "raw_16bit": (meta or {}).get("is16"),
        "roi_drawn_on_processed": (meta or {}).get("draw_roi"),
        "outputs": stats,
        "csv_rows": rows,
        "total_dropped": sum(st.get("dropped", 0) for st in stats.values()),
        "lossless": all(st.get("dropped", 0) == 0 for st in stats.values()),
    }
    for name, st in stats.items():
        key = "raw_settings" if name == "raw" else "settings"
        manifest.setdefault("requested", {})[name] = (meta or {}).get(key)
    path = session / "manifest.json"
    try:
        path.write_text(json.dumps(manifest, indent=2, default=str))
    except OSError as e:
        print(f"[record] manifest write failed: {e}")
    # stop() empties the spools; remove the empty dirs so the session folder
    # contains only deliverables.
    for d in session.glob(".spool_*"):
        try:
            d.rmdir()
        except OSError:
            pass
    return str(path)


@app.get("/api/record/encoder-info")
async def record_encoder_info():
    """What the UI offers: valid values plus what this machine can actually do.
    Offered blind, a preset list is a guess — NVENC may not exist at all."""
    import shutil as _shutil
    return {"encoders": ENCODERS, "presets": NVENC_PRESETS, "tunes": NVENC_TUNES,
            "rate_controls": RATE_CONTROLS, "multipass": MULTIPASS,
            "bit_depths": BIT_DEPTHS,
            "defaults": default_encoder_settings(),
            "ffmpeg": bool(_shutil.which("ffmpeg")),
            "nvenc_available": "hevc_nvenc" in _nvenc_probe()}


def _nvenc_probe() -> list:
    """Which nvenc encoders this machine can actually run.

    The old code started nvenc, waited 0.6s, and silently fell back to x264 if
    the process had died — so a recording could be many times larger than asked
    for with nothing on screen saying so. This reports the truth up front.
    """
    import subprocess as _sp, re as _re
    try:
        out = _sp.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True,
                      text=True, timeout=10).stdout
    except Exception:
        return []
    return _re.findall(r"^\s*\S+\s+(\S+_nvenc)\b", out, __import__("re").MULTILINE)


@app.post("/api/record/test-encode")
async def record_test_encode(data: dict = None):
    """Run 30 frames through the real encoder with the given settings and report
    whether it worked. Better than finding out 40 minutes into a session."""
    data = data or {}
    settings = _validate(data.get("encoder_settings") or {})
    import tempfile, subprocess as _sp
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "test.mkv"
        cmd = build_command(out, 30, 320, 240, False,
                            10 if settings["bit_depth"] in ("source", "10") else 8,
                            settings)
        try:
            p = _sp.Popen(cmd, stdin=_sp.PIPE, stderr=_sp.PIPE)
        except Exception as e:
            return {"ok": False, "encoder": settings["encoder"], "error": str(e)}
        frame = bytes(320 * 240)
        try:
            for _ in range(30):
                p.stdin.write(frame)
            p.stdin.close()
        except Exception:
            pass
        try:
            err = p.stderr.read().decode(errors="replace")
            p.wait(timeout=30)
        except Exception as e:
            p.kill()
            return {"ok": False, "encoder": settings["encoder"], "error": str(e)}
        ok = p.returncode == 0 and out.exists() and out.stat().st_size > 0
        return {"ok": ok, "encoder": settings["encoder"], "returncode": p.returncode,
                "bytes": out.stat().st_size if out.exists() else 0,
                "error": "" if ok else err[-800:], "command": " ".join(cmd)}


def _clahe_active() -> bool:
    f = _filter_pipeline.get("filter_clahe")
    return bool(f and f["enabled"])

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
    """MJPEG fan-out.

    Two properties matter here and both were defects:
      1. This must NOT re-encode. `forward` takes the already-encoded JPEG that
         `state.broadcast_frame` published once per frame. Re-encoding here made
         producer cost O(clients) (100 -> 26 fps at 24 sessions).
      2. This must NOT hold a thread per client. The old
         `run_in_executor(None, q.get, ...)` blocked one pool thread for the
         life of every connection, so 24 idle tabs left the server with 130
         threads and starved every other to_thread caller. An asyncio.Queue
         woken via call_soon_threadsafe needs no thread at all.
    """
    import uuid
    client_id = str(uuid.uuid4())
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(maxsize=2)
    register_frame_consumer()

    # The display ticker is the pacer: it samples the latest frame on its own
    # interval, encodes only when the frame actually changed, and re-publishes a
    # deliberately held frame (paused video) so the stream stays live. Clients
    # therefore need no per-client dedup -- one shared encode feeds everyone.
    retained: list[bytes] = [b""]

    def _source_is_idle() -> bool:
        """True when the source is deliberately producing nothing (paused video).

        A paused video is a *live* stream showing a still frame. Treating its
        silence as a dead camera replaced the picture with the NO CAMERA SIGNAL
        placeholder after 5 s, which is the opposite of what the operator asked
        for when they hit pause.
        """
        with state_lock:
            return bool(state.source_type == "video" and state.video_paused)

    def forward(_snapshot=None):
        # Driven by the display tick, not the producer's per-frame `frame` event.
        #
        # A paused video halts the producer, so `frame` never fires and a
        # `frame`-driven fan-out has nothing to push -- the stream then fell back
        # to a 5 s heartbeat resend (one frame every 5 s, not 30/s). The ticker
        # already re-publishes a deliberately held frame once per interval, so
        # subscribing to `display_tick` is what keeps a paused stream live.
        #
        # No version dedup here on purpose: the ticker's identity check is what
        # suppresses redundant encodes, and it deliberately re-publishes while
        # the source is idle. Deduping on `display_version` would drop exactly
        # those held-frame re-publishes (the version does not advance), which is
        # how the stream went silent after a single frame.
        data, _version = get_display_snapshot()
        if not data:
            return
        retained[0] = data
        try:
            loop.call_soon_threadsafe(_offer, data)
        except RuntimeError:
            pass  # loop closed / client gone

    def _offer(data):
        if q.full():
            try: q.get_nowait()   # drop oldest: a viewer wants the newest frame
            except asyncio.QueueEmpty: pass
        try: q.put_nowait(data)
        except asyncio.QueueFull: pass

    async def _gen():
        # Register/unregister inside the generator: a finally around the
        # StreamingResponse *return* runs before the response is consumed.
        bus.on("display_tick", forward)
        stale = 0
        try:
            while True:
                try:
                    jpg = await asyncio.wait_for(q.get(), timeout=5.0)
                    stale = 0
                except asyncio.TimeoutError:
                    if _source_is_idle() and retained[0]:
                        # Paused video: keep the last good frame on screen. A
                        # heartbeat re-send keeps the still image alive in the
                        # browser and keeps the connection open.
                        jpg = retained[0]
                        stale = 0
                    else:
                        with state_lock:
                            live = state.source_type == "video"
                        if live:
                            # Running but starved: resend what we have rather
                            # than claiming the camera is gone.
                            jpg = retained[0] or _make_placeholder()
                            stale += 1
                        else:
                            # Genuinely unavailable/stopped source.
                            jpg = _make_placeholder()
                            stale += 1
                        if stale > 12:
                            break
                yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n")
        finally:
            bus.off("display_tick", forward)
            unregister_frame_consumer()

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
                execute_hardware_command({"set_pressure": {"channel": int(msg.get("idx", 0)) + 1,
                                                           "pressure": float(msg.get("value", 0))}}, _pump, _stage)
            elif cmd == "zero_pump":
                execute_hardware_command({"zero_pressure": {"channel": int(msg.get("idx", 0)) + 1}}, _pump, _stage)
            elif cmd == "move_abs":
                execute_hardware_command({"move_abs": {"axis": msg.get("axis", "x"),
                                                       "distance": float(msg.get("value", 0))}}, _pump, _stage)
            elif cmd == "move_rel":
                execute_hardware_command({"move_rel": {"axis": msg.get("axis", "x"),
                                                       "distance": float(msg.get("delta", 0))}}, _pump, _stage)
            elif cmd == "stage_jog":
                axis = msg.get("axis", "x"); delta = float(msg.get("delta", 0))
                if axis in ("x", "y", "z") and delta:
                    with state_lock:
                        step = state.stage_settings.get(axis, {}).get("stepsize", 100)
                    execute_hardware_command({"move_rel": {"axis": axis, "distance": delta * step}}, _pump, _stage)
            elif cmd == "stage_zero":
                execute_hardware_command({"stage_zero": {"axis": msg.get("axis") or "all"}}, _pump, _stage)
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
            if state.recording or state.record_draining:
                # P21: the backlog, not the encoded count, is the number the
                # operator needs. "Captured" climbing while "waiting to encode"
                # stays high is exactly the state that used to lose frames.
                backlog = max((s.depth for s in (_raw_saver, _proc_saver)
                               if s is not None), default=0)
                with state_lock:
                    state.record_backlog = backlog
                    done = 0 if state.recording else backlog
                    state.record_progress = float(done)
            _watchdog.heartbeat("camera")
            state.worker_ticks += 1
    except asyncio.CancelledError:
        raise


def _on_frame_produced(frame, source_frame=None):
    """Runs on the camera/sim producer thread for EVERY frame (Qt parity:
    processing at capture rate, UI decoupled)."""
    try:
        state.worker_ticks += 1
        if state.recording:
            # P21: the RAW file gets the unfiltered camera frame; the PROCESSED
            # file gets the filter chain's output. Two conversions, two spools,
            # one producer — and neither waits on the other's encoder.
            #
            # Each saver has its OWN sampled-frame counter (it drops to the
            # requested recording fps), so `source_frame` is stamped onto every
            # frame handed to ffmpeg as a sidecar. The CSV logs every source
            # frame, so this number is the only way to line a recorded frame up
            # with the measurements that describe it.
            if _raw_saver is not None:
                gray = _frame_to_record_gray(frame, _raw_saver)
                if gray is not None:
                    state.worker_rec_attempts += 1
                    _raw_saver.write_frame(gray, source_frame)
            if _proc_saver is not None:
                processed = _frame_to_record_gray(frame, _proc_saver)
                if processed is not None:
                    if _record_meta.get("draw_roi") and _roi_overlay is not None:
                        processed = _roi_overlay(processed)
                    _proc_saver.write_frame(processed, source_frame)
        if _tracker_engine.has_active():
            results = _tracker_engine.process(frame)
            for r in results:
                if r.edge_event:
                    _main_loop.call_soon_threadsafe(
                        lambda result=r: asyncio.create_task(_handle_edge_event(result)))
    except Exception:
        import traceback; traceback.print_exc()


def _roi_overlay(gray):
    """Burn the histogram ROI's bounds into the PROCESSED recording.

    P21: a recording that does not show which box the analysis was restricted to
    is not reproducible. The raw file is never touched by this — it is the
    unfiltered reference.
    """
    roi = _histogram_roi
    if not roi:
        return gray
    x1, y1, x2, y2 = (int(round(v)) for v in roi)
    h, w = gray.shape[:2]
    x1, x2 = sorted((max(0, min(w, x1)), max(0, min(w, x2))))
    y1, y2 = sorted((max(0, min(h, y1)), max(0, min(h, y2))))
    if x2 <= x1 or y2 <= y1:
        return gray
    out = gray.copy()
    # Yellow dashes, matching the on-screen ROI so the file and the view agree.
    for x in range(x1, x2):
        for y in (y1, y2):
            if (x - x1) % 8 < 4:
                out[y, x] = 255
    for y in range(y1, y2):
        for x in (x1, x2):
            if (y - y1) % 8 < 4:
                out[y, x] = 255
    return out


def _frame_to_record_gray(frame, saver):
    """Select the recording source for ONE output. The raw saver wants the
    camera's own bits (16-bit when the camera gives them); the processed saver
    always takes the filtered 8-bit frame the filter chain already produced."""
    import cv2
    if getattr(saver, "rec_mode", "gray8") == "gray8":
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
        if not action.enabled or action.edge not in (result.edge_event, "both"):
            continue
        tracker.last_action = f"{result.edge_event}:{action.target}:{action.command}"
        if action.target == "script":
            try:
                if _script_engine.running:
                    continue
                commands = await asyncio.to_thread(_load_script_cached, action.command)
                # P24: start pred_wait's clock HERE, at the edge, not inside
                # run(). The two are separated by the create_task hop and whatever
                # else the loop is doing — and pred_wait exists precisely to
                # subtract that. Marking it at script start would bank the
                # queueing delay into the compensation and defeat the point.
                _script_engine.mark_trigger()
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