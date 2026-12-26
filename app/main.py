"""FastAPI application: routes, WebSocket, device orchestration."""
from __future__ import annotations
import json, math, time, asyncio, threading, re, queue, os, signal
from pathlib import Path
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Query
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse, Response, JSONResponse
import cv2
# Module level, not per-function: the 12-bit display paths (screenshot, the
# processed recording frame) inspect and reduce the frame's dtype, and a
# function-local import left `np` undefined there at runtime , a NameError
# that only appeared once the pipeline stopped handing those functions a BGR
# frame and they started looking at the array at all.
import numpy as np

from .state import (state, state_lock, bus, register_frame_queue, unregister_frame_queue,
                    broadcast_frame, get_raw16_frame, get_raw_frame,
                    register_frame_consumer, unregister_frame_consumer,
                    Q_raw, Q_filt, rec_feed_stats, rec_feed_reset, dumps_strict,
                    frame_capture_time)

from .filters import (FilterPipeline, get_pipeline, NEEDS_8BIT, as_gray,
                      start_filter_thread, stop_filter_thread)
from .pumps import create_pump_controller
from .stage import create_stage_controller
from .atomic import atomic_write
from .scripts import (ScriptEngine, list_scripts, load_script, save_script, delete_script,
                      ScriptError, sleep_exact)
from .trackers import TrackerEngine, ChannelTracker
from .datalogger import DataLogger
from .hardware_poller import HardwarePoller
from .video import (VideoSaver, build_command, default_encoder_settings,
                   _validate, ffmpeg_exe, ENCODERS, NVENC_PRESETS, NVENC_TUNES,
                   RATE_CONTROLS, MULTIPASS, BIT_DEPTHS, SPOOL_BACKENDS, RAW_CODECS)
from .watchdog import DeviceWatchdog, DeviceState
from .session_logger import SessionLogger
from .state import get_latest_frame, peek_latest_frame, get_display_snapshot
from .state import json_safe
from .commands import (CommandError, bind_vars, execute_hardware_command, parse_console_input,
                       registry_payload, script_vars, set_um_per_step, validate_script)
from .logging_bus import log_clear, log_event, log_history
from . import timings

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
_hardware_poller: HardwarePoller | None = None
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
        # histogram_roi: the ROI is per session now and is never read back.
        for legacy in ("sim", "sim_source", "sim_clip", "histogram_roi"):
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
    atomic_write(CONFIG_PATH, lambda f: json.dump(cfg, f, indent=2))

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
            # Parameters only. Every filter starts OFF, whatever a hand-edited or
            # older config.json says: the operator turns on what they need.
            _filter_pipeline.set(name, False, spec.get("params") or {})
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


def _poll_hz(cfg: dict) -> float:
    """The hardware poll rate kept in config.json (Recording tab); 100 Hz if unset."""
    try:
        v = float(cfg.get("hardware_poll_hz", 100.0))
    except (TypeError, ValueError):
        return 100.0
    return v if math.isfinite(v) and v > 0 else 100.0


def _start_all_devices(cfg: dict | None = None):
    """Re-create real camera, pump, stage, and script engine from defaults."""
    global _camera_thread, _pump, _stage, _script_engine, _hardware_poller
    cfg = cfg if cfg is not None else _load_config()
    _stop_camera_sources()
    if _hardware_poller is not None:
        _hardware_poller.stop()
    for device in (_pump, _stage):
        if device is not None and hasattr(device, "close"):
            device.close()
    camera_cfg = cfg.get("camera", {})
    from .camera import CameraThread
    _camera_thread = CameraThread(
        exposure=camera_cfg.get("exposure", 100), gain=camera_cfg.get("gain", 0),
        width=camera_cfg.get("width", 1936), height=camera_cfg.get("height", 1216),
        bit_depth=camera_cfg.get("bit_depth", 8))
    # "connecting" is set BEFORE the thread starts. It used to be set further
    # down, after the pumps and the stage had connected (the stage alone takes
    # two seconds), by which time the camera was already streaming: its
    # "streaming" was overwritten and the badge said "connecting" for good.
    with state_lock:
        state.devices.camera = "connecting"
    _camera_thread.start()
    # MALDI_NO_HARDWARE=1 (`maldi-web --no-hardware`): a second server started
    # for a check must not attach to the pumps the real one is driving.
    no_hw = os.environ.get("MALDI_NO_HARDWARE") == "1"
    _pump = None if no_hw else create_pump_controller()
    _stage = None if no_hw else create_stage_controller()
    _script_engine = ScriptEngine(_pump, _stage)
    _hardware_poller = HardwarePoller(lambda: _pump, lambda: _stage, state, state_lock, _watchdog,
                                      lambda: _hardware_logger(), target_hz=_poll_hz(cfg))
    _hardware_poller.start()
    with state_lock:
        state.devices.pumps = _device_label(_pump)
        state.devices.stage = _device_label(_stage)
        state.source_type = "live"
        state.source_path = None
        state.pump_pressures = [None, None]
        state.stage_x = state.stage_y = state.stage_z = None
        state.last_error = ""
    log_event("SYSTEM", f"Devices requested: pumps={state.devices.pumps}, stage={state.devices.stage}")


_stopping = False      # Ctrl+C was pressed: responses that never end must end


def _end_streams_on_exit() -> None:
    """Ctrl+C: uvicorn waits for every open response to finish before it shuts
    down, and the video stream never finishes, so the server hung for as long as
    a page was open. Tell the streams first, then hand the signal to uvicorn."""
    if threading.current_thread() is not threading.main_thread():
        return                                   # signals can only be set there
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        prev = signal.getsignal(sig)

        def on_exit(signum, frame, prev=prev):
            global _stopping
            _stopping = True
            try:
                loop.call_soon_threadsafe(bus.emit, "shutdown")   # wake the streams
            except RuntimeError:
                pass                             # the loop is already closed
            if callable(prev):
                prev(signum, frame)

        signal.signal(sig, on_exit)


@app.on_event("startup")
async def startup():
    _end_streams_on_exit()
    cfg = _load_config()
    # P7C: the filter thread outlives individual sources -- a source switch
    # empties the pool rather than replacing the consumer. Started BEFORE the
    # camera so no frame is ever grabbed with nothing draining the pool, which
    # would drop the first frames of every session.
    start_filter_thread()
    # P7D: the tracker consumes the filtered pool. Started here too, so a
    # tracker is never left draining nothing while frames pile up in a slot
    # nobody reads.
    start_tracker_thread()
    _start_all_devices(cfg)
    _apply_startup_defaults(cfg)
    global _session_logger
    _session_logger = SessionLogger(log_dir=str(ROOT / "logs"))
    _watchdog.register_device("camera", expected_hz=30.0, on_state_change=_on_device_state)
    _watchdog.register_device("pumps", expected_hz=5.0, on_state_change=_on_device_state)
    _watchdog.register_device("stage", expected_hz=5.0, on_state_change=_on_device_state)
    _watchdog.start_monitoring()
    # Trackers are per server session: they are not loaded from (or saved to)
    # trackers.json any more. A characterization run brings its own back from
    # its config.json (see lhs_load). The histogram ROI is per session too.
    _tracker_engine.set_um_per_px(_optics()["current_um_per_px"])

def _on_device_state(name, new_state, message):
    with state_lock:
        # A recovery is not an error: it clears that device's error instead of
        # replacing it with "camera: healthy: Heartbeat restored", which the
        # page showed as an error banner that never went away.
        if new_state == DeviceState.HEALTHY:
            if state.last_error.startswith(f"{name}: "):
                state.last_error = ""
        else:
            state.last_error = f"{name}: {new_state.value}: {message}"
    if _session_logger:
        _session_logger.log_event("watchdog", {"device": name, "state": new_state.value, "message": message})

@app.on_event("shutdown")
async def shutdown():
    if _camera_thread:
        _camera_thread.stop()
    # P7C: stop the consumer before the producer's frames are abandoned, and
    # before the savers are drained, so the thread cannot be mid-ingest writing
    # into a saver that is closing.
    stop_filter_thread()
    stop_tracker_thread()
    global _hardware_poller
    if _hardware_poller is not None:
        _hardware_poller.stop()
        _hardware_poller = None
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


def _first_paint(html: str) -> str:
    """Fill in the device chips and the frame shape as of now. The page used to
    wait for its first /ws state for both: for that moment the chips were
    missing and the video was drawn at a default 16:10, stretched. The page's
    renderChips() and updateUI() take over from the first state message."""
    import html as _html
    with state_lock:
        st = json.loads(state.to_json())
    w, h = st.get("frame_w") or 0, st.get("frame_h") or 0
    if w and h:
        html = html.replace('<html lang="en">',
                            f'<html lang="en" style="--stream-ar: {w / h:.6f}; --stream-aspect: {w} / {h}">', 1)
    # The same classes as renderChips() in app.js.
    ok, warn = {"streaming", "connected", "video", "live"}, {"connecting", "stopped", "starting"}
    chips = []
    for name, status in (st.get("devices") or {}).items():
        wd = ((st.get("watchdog") or {}).get(name) or {}).get("state", "")
        cls = ("chip-ok" if status in ok else "chip-warn" if status in warn
               else "chip-idle" if status in ("unavailable", "disconnected") else "chip-err")
        if wd and wd != "healthy":
            cls = "chip-warn" if wd in ("degraded", "unresponsive", "recovering") else "chip-err"
        chips.append(f'<span class="device-chip {cls}">{_html.escape(f"{name}: {status}")}</span>')
    return html.replace('<div id="device-status"></div>', f'<div id="device-status">{"".join(chips)}</div>', 1)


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
    html = _first_paint(html)
    return Response(content=html, media_type="text/html",
                    headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})

# ── Config ──────────────────────────────────────────────────────
@app.get("/api/config")
async def get_config():
    return _load_config()

@app.post("/api/config")
async def post_config(data: dict):
    # The page merges into a cached copy of the whole file, so its body can
    # carry a stale "optics" block. /api/optics owns that one: drop it here.
    data = {k: v for k, v in data.items() if k not in ("optics", "histogram_roi")}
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


@app.get("/api/timings")
async def get_timings():
    """Per-frame latency breakdown of the capture thread, polled at 30 Hz.

    Its own route rather than a field on /api/state: this is a nested,
    changing payload, /api/state is polled by other code, and putting a
    high-churn body on the shared state route would bloat every consumer of it.

    `rows` is the display contract and is assembled here rather than in the
    client so the em-dash rule is enforced in one place:

      * a row that has never run is reported with `ms: null`, which the UI
        renders as an em-dash. It is NOT reported as 0.0, because "not
        applicable" and "costless" are different facts and conflating them
        produces a confidently wrong number.
      * `applies_to` says whether a row belongs to the current source at all,
        so the UI can grey out camera-only or file-only rows instead of either
        hiding them or pretending they cost nothing.

    `consistent` is the instrument's self-check: the parts should add up to
    `total_ms` and `consistent` says whether they do. That check deliberately
    includes the source row, because `frame_total` does too.

    `sum_ms` is NOT that sum. It is `our_work_ms` , the same figure Headroom is
    measured against, so that Sum and Headroom reconcile: sum_ms + headroom_ms
    == allowance_ms. Displaying the two as a pair that does not subtract to the
    frame interval is what made the panel unreadable. At 100 fps it showed Sum
    7.5 ms and Headroom 6.5 ms, and the operator's own subtraction (10.0 - 7.5 =
    2.5) disagreed with the panel by exactly the 4 ms of file decode that Sum
    charged and Headroom forgave.
    """
    snap = timings.snapshot()
    total = timings.total_ms()
    with state_lock:
        source = state.source_type
    live = source != "video"
    # Scoped to the current source. Switching from camera to file leaves the
    # camera's `grab`/`inflate` rows in the registry, and summing them alongside
    # the file's `decode` double-counts two different sources , the self-check
    # reported 11.1 ms against a 6.0 ms total until this was scoped. Rows that
    # no longer apply are still returned (greyed out, not hidden) so the panel
    # can say "this is not running" rather than silently dropping it.
    all_rows = _timing_rows(snap, live)
    # `ms` is None for a row that has never run (see _timing_rows), so the sum
    # must skip those , summing them raised TypeError and took /api/timings to a
    # 500, which the panel polls at 30 Hz. A browser check found it: the API
    # returned fine when every row had a value and broke the moment a dashed
    # row was introduced.
    parts, our_work = _sums(all_rows)
    # P7E: consistency is now PER THREAD. Each thread's top-level rows must add
    # up to that thread's own total -- capture to frame_total, filter to
    # filter_total, tracker to track_total. A single flat check across all three
    # is not a weaker version of the same thing, it is a meaningless one: the
    # threads run at different rates, so a capture "frame" and a filter "frame"
    # are not the same moment, and adding their costs describes no turn of any
    # loop. `consistent` stays as the CAPTURE turn's verdict because that is the
    # one the operator's Headroom is measured against.
    def _reconciles(thread):
        want = timings.thread_total_ms(thread)
        got = timings.group_sum_ms(thread)
        if want <= 0.0:
            return None          # thread has not run yet; not a disagreement
        return abs(got - want) <= 0.05 * max(want, 0.001)

    per_thread = {t: _reconciles(t) for t in timings._TOP_LEVEL_BY_THREAD}
    consistent = bool(per_thread[timings._THREAD_CAPTURE])
    # `our_work` is the budget: every top-level stage EXCEPT the source itself.
    # Why the source is excluded, and why it is not the same as "idle time", is
    # spelled out on _sums and must not be shortened there.
    #
    # What predicts dropped frames is the work we do once the frame is in hand,
    # and that is exactly what `our_work` measures and Headroom compares to the
    # budget.
    src_row = snap.get("Capture", {}).get("grab" if live else "decode")
    source_ms = src_row["ms"] if src_row else 0.0
    our_work = round(sum(r["ms"] for r in all_rows
                         if r["ms"] is not None and r["applies"]
                         and _is_top_level(r["group"], r["key"])
                         and r["key"] not in ("grab", "decode")), 3)
    # P7E: the other two threads' turns, reported but NOT added to the budget.
    # Headroom predicts whether the CAMERA drops frames, and only the capture
    # turn can: the other threads absorb their own backlog in a drop-oldest pool.
    # Adding their costs to Headroom would report a shortfall that cannot cause
    # the drop the operator is watching for.
    thread_ms = {t: round(timings.group_sum_ms(t), 3)
                 for t in timings._TOP_LEVEL_BY_THREAD}
    with state_lock:
        nominal = state.fps_nominal
        dropped = state.frames_dropped
    allowance = round(1000.0 / nominal, 2) if nominal and nominal > 0 else 0.0
    return {
        "groups": snap,
        "total_ms": total,
        # our_work, NOT parts. The displayed Sum is the same quantity Headroom is
        # measured from, so the two rows reconcile against the frame interval.
        # `parts` stays internal to the self-check above, which must include the
        # source row because `frame_total` does.
        "sum_ms": our_work,
        # The self-check's own sum, for diagnosis. Exposed because when
        # `consistent` goes false the first question is always "by how much",
        # and recomputing it from the rows by hand while frames are arriving is
        # how the earlier 11.1-vs-6.0 ms bug got diagnosed.
        "parts_ms": parts,
        "consistent": consistent,
        # P7E: each thread's own verdict, and each thread's own turn cost. A
        # `None` means that thread has not run yet, which is NOT a disagreement:
        # conflating "no data" with "the parts do not add up" is how an
        # instrument reports a problem that does not exist.
        "thread_consistent": per_thread,
        "thread_ms": thread_ms,
        "stale_s": timings.age_seconds(),
        "source": source,
        "source_fps": round(nominal, 1) if nominal else 0.0,
        "source_ms": source_ms,
        "our_work_ms": our_work,
        "allowance_ms": allowance,
        "headroom_ms": round(allowance - our_work, 2) if allowance else 0.0,
        "frames_dropped": dropped,
        # The roll-ups are dropped here rather than never recorded, because
        # `parts`, `our_work` and the consistency check all read them. They are
        # still measured, still used for the arithmetic, and simply not shown.
        "rows": [r for r in all_rows if (r["group"], r["key"]) not in _ROLLUP_ROW_KEYS],
    }


def _filter_labels() -> dict[str, str]:
    """Internal filter name -> display label, built once.

    Filter labels come from the registry and never change at runtime, so this is
    computed at import rather than per poll: /api/timings runs at 30 Hz and
    rebuilding a dict on every call would be work purely for a display concern.
    """
    out = {}
    try:
        for f in _filter_pipeline.as_list():
            out[f["name"]] = f.get("label", f["name"])
    except Exception:
        pass
    return out


_FILTER_LABELS = _filter_labels()


def _is_top_level(group: str, key: str) -> bool:
    """Whether a row is a stage of the frame rather than something nested
    inside one. Mirrors timings._TOP_LEVEL, which the server-side sum uses; the
    UI needs the same distinction to avoid adding up a total and its children."""
    return (group, key) in timings._TOP_LEVEL


def _sums(rows: list) -> tuple[float, float]:
    """The frame's own sum, and the sum of everything except the source.

    Returns `(parts, our_work)`. These are NOT the same number and conflating
    them is what broke the panel: Sum displayed `parts` while Headroom was
    measured from `our_work`, so the two rows did not subtract to the frame
    interval. Anything wanting to show Sum now shows `our_work`.

      parts     every top-level stage, source included. Compared against
                `frame_total`, which also includes the source, so the
                instrument's self-check stays meaningful.
      our_work  the same minus the source row. The budget, because it is the
                work that could actually cause a dropped frame.

    The source row is excluded because it belongs to the source, not to the
    processing budget. On the camera that is unambiguous: `grab` includes the
    blocking wait for the next sensor frame, which IS the frame interval rather
    than latency we could reduce. On a file the reasoning differs but the
    conclusion does not: `decode` is the cost of getting THIS file's frames, set
    by the codec and resolution the operator recorded, and the filter chain can
    be neither credited nor blamed for it.

    Excluded is NOT the same as idle, and the panel does not claim it is. The
    pacer `time.sleep(delay)` runs at app/camera.py:630, AFTER the decode timer
    closes, so the several ms measured there is genuine decode work. It is
    excluded from the budget because it belongs to the source, not because it
    does nothing. The row tooltip says exactly that; a timing panel that
    misreports its own cost is worse than one that reports nothing.

    Rows with `ms: None` are skipped rather than treated as 0.0: summing None
    raised TypeError and took /api/timings to a 500 at 30 Hz, which only
    reproduced once a dashed row existed.

    Split out as a function purely so it can be asserted directly with
    synthetic rows. This arithmetic is the part a browser check can only reach
    by trusting the live numbers to happen to be non-degenerate.
    """
    top = [r for r in rows
           if r["ms"] is not None and r["applies"]
           and _is_top_level(r["group"], r["key"])]
    parts = round(sum(r["ms"] for r in top), 3)
    our_work = round(sum(r["ms"] for r in top
                         if r["key"] not in _SOURCE_ROW_KEYS), 3)
    return parts, our_work


# The source rows, by key. Mutually exclusive: a live camera runs `grab`, a
# file runs `decode`. Both are excluded from the budget.
#
# Key alone, not (group, key): the `_is_top_level` whitelist above has already
# narrowed `top` to Capture/Filters stages, and "grab"/"decode" are not filter
# registry names, so a collision is not reachable from the panel. Kept as a
# named set anyway so the two places that mean "the source row" cannot drift.
_SOURCE_ROW_KEYS = frozenset({"grab", "decode"})


# Row metadata for the Timings panel: label, which sources the row can possibly
# apply to, and an optional tooltip note. `video_only` / `live_only` drive the
# greying-out so the panel never implies a cost that is not being paid.
#
# Labels are operator-facing, so they are the display name and nothing else: no
# "BGR->gray convert", no "Camera grab (source)". The source is already
# expressed by whether the row is greyed out, and spelling it into the label
# says it twice. Per-filter rows get their display label from the filter
# registry at render time, with the ROI scope in its own column.
#
# The third element is the row's tooltip. It is populated only where the number
# needs a caveat the label cannot carry: the two source rows sit directly above
# a Sum they deliberately do not contribute to, and a reader who does not know
# that will read the omission as a bug.
_TIMING_ROW_META = {
    # "Includes the wait for the sensor" is the honest description of a
    # blocking RetrieveResult: on a healthy stream most of this window IS the
    # frame interval. Not "transfer only", which would overstate how much of it
    # we could ever reduce.
    "grab": ("Camera", {"live"},
             "Sensor transfer and unpack, including the blocking wait for the "
             "next frame. This belongs to the source, so it is left out of Sum "
             "and Headroom on purpose."),
    # Deliberately NOT described as "sleeping". The pacer sleep at
    # app/camera.py:630 runs after this timer closes, so this is real decode
    # work. It is excluded because it is the cost of the file the operator
    # recorded, not because it is idle.
    "decode": ("File decode", {"video"},
               "Real decode work, not idle time: the sleep that pads frames to "
               "the source rate is timed separately. It is excluded from Sum "
               "and Headroom because it is the cost of this file's codec and "
               "resolution, not something the processing pipeline adds."),
    "inflate":     ("BGR inflate", {"live"}, None),
    "downconvert": ("12 to 8 reduce", {"live"}, None),
    "filter_total": ("All processing", {"live", "video"}, None),
    "roi_copy":    ("ROI copy", {"live", "video"}, None),
    "to_gray":     ("To gray", {"live", "video"}, None),
    "wall_detect": ("Wall detect", {"live", "video"}, None),
    # P7E: `handoff` is the capture thread handing the frame to its pool;
    # `broadcast` is the filter thread publishing to the bus and display. Two
    # different threads at two different points, so they must not share a label.
    "handoff":    ("Pool handoff", {"live", "video"}, None),
    "broadcast":   ("Frame handoff", {"live", "video"}, None),
    "raw_spool":   ("Raw save", {"live", "video"}, None),
    "proc_spool":  ("Processed save", {"live", "video"},
                    "Total per-frame processed-side recorder cost. Includes the "
                    "CSV ordering wait (proc_csvwait) and the compose "
                    "(proc_compose); a large figure here is usually the wait, "
                    "not the save."),
    "proc_csvwait": ("CSV wait", {"live", "video"},
                     "Time the processed thread spent waiting for the raw "
                     "thread's data.csv to reach this frame. Ordering "
                     "handshake, not save cost."),
    "proc_compose": ("Compose view", {"live", "video"},
                     "The BGR inflate plus overlay drawing for processed.mkv, "
                     "excluding the CSV wait."),
    "frame_total": ("Capture turn", {"live", "video"}, None),
    # P7E: the filter and tracker threads each have their own turn total. They
    # are roll-ups like ingest_frame, so the panel must not list them as rows
    # alongside the parts they contain.
    "filter_total": ("Filter turn", {"live", "video"}, None),
    "track_total":  ("Tracker turn", {"live", "video"}, None),
    "ingest_total": ("Filters", {"live", "video"}, None),
    "ingest_frame": ("All processing", {"live", "video"}, None),
}

# Roll-ups are measured and summed but NOT DISPLAYED. Each one overlaps the rows
# beneath it: "Filters" is the total of the per-filter rows in its own group, and
# "All processing" is the total of the Filters, Tracking and Publish groups
# together. Shown alongside the parts, both are numbers the operator has to
# re-derive by hand, and they made the table look like it had more stages than it
# has. The panel now lists leaf stages only, and states the two numbers that
# actually matter at the bottom: Sum and Headroom.
_ROLLUP_ROW_KEYS = frozenset({
    ("Filters", "ingest_total"),
    ("Filters", "ingest_frame"),
    # P7E: the two new per-thread totals are roll-ups exactly as ingest_frame is
    # -- listing them as rows would show a number and its own children side by
    # side and invite the reader to add them.
    ("Total", "filter_total"),
    ("Total", "track_total"),
})


def _timing_rows(snap: dict, live: bool) -> list:
    """Flatten the snapshot into ordered display rows, marking non-applicable ones.

    Every KNOWN row is emitted, whether or not it has been recorded yet. A
    camera-only session has never run `decode`, so a snapshot-driven list would
    simply omit it , and "the file-decode row is missing" reads as an
    incomplete panel, whereas "File decode , " reads as "not applicable, and
    here is why". That distinction is the whole point of the em-dash rule, so
    the row must be present and empty rather than absent.

    Groups keep their natural order (Capture, Filters, Tracking, Publish,
    Recording, Total) and rows within a group keep registry order, which is the
    order the pipeline actually runs them in. The roll-up rows are still
    returned here, because the caller sums them; get_timings strips them from
    the displayed list.
    """
    order = ["Capture", "Filters", "Tracking", "Publish", "Recording", "Total"]
    rows = []
    for group in order:
        items = snap.get(group)
        if group == "Capture" and not items:
            # A capture source is always running by the time this is polled, but
            # do not rely on that: the panel is more useful with a dashed row
            # than with a missing group header.
            items = {}
        group_rows = []
        for name, data in (items or {}).items():
            if name in ("filter_total", "frame_total"):
                continue  # reported as the group headline, not as a row
            label, sources, note = _TIMING_ROW_META.get(
                name, (name, {"live", "video"}, None))
            # A row keyed on a filter's internal name ("histogram_mask", or
            # "histogram_mask (roi)") gets the operator-facing label instead
            # ("Histogram Mask"). An internal identifier is not a label.
            scope = None
            if group == "Filters":
                # " (roi)" is SIX characters including the leading space. An
                # earlier [:-5] left "histogram_mask " with a trailing space, the
                # registry lookup missed, and the raw internal name leaked
                # through to the panel labelled "histogram_mask (roi)".
                base = name[:-6] if name.endswith(" (roi)") else name
                if base in _FILTER_LABELS:
                    label = _FILTER_LABELS[base]
                    scope = "roi" if name.endswith(" (roi)") else "full"
            group_rows.append({
                "group": group, "key": name, "label": label, "scope": scope,
                # null, never 0.0 , see the em-dash rule in get_timings.
                "ms": data["ms"], "last": data["last"], "max": data["max"],
                "n": data["n"],
                # Server-supplied tooltip. The client APPENDS its state
                # ("Not running") to this rather than replacing it: an earlier
                # version assigned tr.title unconditionally and wiped it, so a
                # running row lost its note exactly when it needed it most.
                "note": note,
                # False once the stage has not run for a few frames. The UI
                # renders "off" rather than leaving the last number on screen,
                # which is what made a disabled filter look like it still cost
                # 0.222 ms.
                "live": data["live"],
                "applies": ("live" if live else "video") in sources,
            })
        # The counterpart source stage is always shown, dashed, so the operator
        # can see both and which one is running.
        for key, (label, sources, note) in _TIMING_ROW_META.items():
            if not key.startswith(("grab", "decode")):
                continue
            if any(r["key"] == key for r in group_rows) or any(
                    r["key"] == key for r in rows):
                continue
            group_rows.append({
                "group": group, "key": key, "label": label, "scope": None,
                "ms": None, "last": None, "max": None, "n": 0,
                "note": note,
                "live": False,
                "applies": ("live" if live else "video") in sources,
            })
        rows.extend(group_rows)
    return rows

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
        # desired comes from the firmware's own setpoints (P: telemetry carries
        # them), not a host-side echo: a firmware stop snaps its setpoints to
        # the current position, and the UI must show that, not a stale target.
        sx, sy, sz = _stage.get_setpoints()
        state.stage_desired_x, state.stage_desired_y, state.stage_desired_z = sx, sy, sz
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
    which is not the same as commanding speed 0 , that just commands a slow
    approach and leaves the step queue running. There was previously no way to
    stop all axes at once; every control was per-axis.
    """
    value = axis or "all"
    if value not in ("x", "y", "z", "all"): raise HTTPException(400, "Axis must be x, y, z, or all")
    # The firmware stop ('S') has no axis argument: it halts every axis. Send it
    # once and report that, rather than claiming a single-axis stop.
    axes = ["x", "y", "z"]
    if _stage is not None:
        try: _stage.jog_stop(value)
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
    # Same reasoning for the timings registry: the outgoing source's stages
    # belong to it, not to whatever replaces it. Without this the Timings panel
    # carried the camera's `grab` and `inflate` into file playback, where they
    # are not being paid for at all.
    # Same reasoning as the timings registry below: the outgoing source's state
    # belongs to it, not to whatever replaces it.
    #
    # P7C: the pools too. A frame the dead source grabbed but the filter thread
    # had not yet drained would otherwise be published, filtered and shown
    # AFTER the operator switched sources -- a frame from the old clip arriving
    # in the new session, which is exactly the class of bug the source_token
    # guard above exists to prevent one field at a time.
    Q_raw.clear()
    Q_filt.clear()
    with state_lock:
        state.pool_drops_raw = 0
        state.pool_drops_filtered = 0
        # P7D: the outgoing source's tracker frames belong to it, not to the
        # source replacing it.
        state.fps_tracker = 0.0
        state.frames_tracked = 0
    global _tracker_total, _tracker_count
    _tracker_total = 0
    _tracker_count = 0
    timings.reset()


def _start_configured_source():
    """Start the live camera source using saved startup defaults."""
    global _camera_thread
    cfg = _load_config().get("camera", {})
    from .camera import CameraThread
    _camera_thread = CameraThread(
        exposure=cfg.get("exposure", 100), gain=cfg.get("gain", 0),
        width=cfg.get("width", 1936), height=cfg.get("height", 1216),
        bit_depth=cfg.get("bit_depth", 8))
    _camera_thread.start()
    with state_lock: state.source_type = "live"


VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".mov"}


@app.get("/api/recordings")
async def list_recordings():
    """List loadable video files under recordings/ (for test playback)."""
    RECORDINGS_DIR.mkdir(exist_ok=True)
    return sorted(str(p.relative_to(ROOT)) for p in RECORDINGS_DIR.iterdir()
                  if p.is_file() and p.suffix.lower() in VIDEO_EXTS)


@app.post("/api/camera/start")
async def camera_start(filepath: str = Query(None)):
    global _camera_thread
    candidate = None
    if filepath:
        # Any video file, from anywhere: the operator picks it in a native
        # dialog. Checked BEFORE the current source is stopped, so a bad path
        # leaves whatever is playing alone.
        candidate = (ROOT / filepath).resolve() if not Path(filepath).is_absolute() else Path(filepath).resolve()
        if candidate.suffix.lower() not in VIDEO_EXTS:
            raise HTTPException(400, f"Not a video file ({', '.join(sorted(VIDEO_EXTS))})")
        if not candidate.is_file():
            raise HTTPException(404, "Recording not found")
    _stop_camera_sources()
    if candidate is not None:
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
    """Camera state in OPERATOR units: exposure ms, gain as a 0-100 percent.

    Reported rather than stored, so one camera's hardware max (48 here) never
    leaks into the UI. `exposure_min`/`exposure_max` come from the device's real
    limits so the exposure slider cannot offer a setting the sensor will refuse.
    """
    cam = _camera_thread
    with state_lock:
        gain_lo = getattr(cam, "gain_min", 0) if cam is not None else 0
        gain_hi = getattr(cam, "gain_max", 100) if cam is not None else 100
        expo_lo = getattr(cam, "expo_min_us", 1) if cam is not None else 1
        # Capped here as well as in camera.py, so the ceiling holds even when the
        # fallback range is in play (no camera / pre-open window).
        from .camera import EXPOSURE_MAX_MS
        expo_hi = min(getattr(cam, "expo_max_us", EXPOSURE_MAX_MS * 1000.0)
                      if cam is not None else EXPOSURE_MAX_MS * 1000.0,
                      EXPOSURE_MAX_MS * 1000.0)
        from .camera import expo_us_to_ms, gain_hw_to_pct
        return {
            "fps": state.fps,
            "exposure": expo_us_to_ms(state.camera_exposure),
            "gain": gain_hw_to_pct(state.camera_gain, gain_lo, gain_hi),
            "exposure_min": expo_us_to_ms(expo_lo),
            "exposure_max": expo_us_to_ms(expo_hi),
            # Width/height are reported because the controls now apply LIVE and
            # then reconcile from this. Without them the sliders could only ever
            # show what was requested, never what the sensor actually granted
            # after clamping the geometry.
            "width": getattr(cam, "width", None) if cam is not None else None,
            "height": getattr(cam, "height", None) if cam is not None else None,
            "device": state.devices.camera,
        }

@app.post("/api/camera/settings")
async def camera_settings(data: dict):
    """Apply exposure/gain/width/height to the active camera (Qt Camera Controls).

    `bit_depth` is different from the rest and is handled separately: it cannot be
    applied to a running stream, because the camera has to be reopened with the
    right pixel format. It is persisted and the camera is restarted, which is
    exactly the interaction the UI already describes , set the depth, hit Apply,
    the camera reopens and streams at that depth. Doing it live (as this
    endpoint used to try) never worked: the open sequence overrode it, so the
    setting looked applied and the camera stayed at 12-bit.
    """
    cam = _camera_thread
    allowed = {k: data[k] for k in ("exposure", "gain", "width", "height", "fps") if k in data}
    depth_changed = "bit_depth" in data and int(data["bit_depth"]) in (8, 12)
    if not allowed and not depth_changed:
        raise HTTPException(400, "No recognized settings in body (exposure/gain/width/height/fps/bit_depth)")
    # Gain is a percentage, so anything outside 0-100 is a client bug, not
    # something to silently clamp. Clamping here would let a caller believe it
    # asked for 150% and got it. Exposure is the opposite case: its valid range
    # is device-dependent (19us..10s here) so the camera thread owns that clamp.
    if "gain" in allowed:
        try:
            gain_pct = float(allowed["gain"])
        except (TypeError, ValueError):
            raise HTTPException(400, f"gain must be a number, got {allowed['gain']!r}")
        if not (0.0 <= gain_pct <= 100.0):
            raise HTTPException(400, f"gain must be 0-100 %, got {gain_pct:g}")
        allowed["gain"] = gain_pct
    try:
        if cam is not None and hasattr(cam, "set_settings"):
            cam.set_settings(**allowed)
            # Geometry is applied by the capture thread (it must stop the stream
            # to write it), so wait for that to land before reading anything
            # back. Without this the readback below is the REQUEST, and the
            # persist writes a clamped or refused value as though it had been
            # applied. Bounded so a stalled capture thread cannot hang the API.
            if hasattr(cam, "wait_for_geometry"):
                cam.wait_for_geometry(2.0)
            # Record what the camera ACTUALLY applied, after clamping. The old
            # code stored the REQUESTED value here, so a gain the camera clamped
            # (or refused outright) was still reported as if it had been
            # applied. cam.set_settings updates cam.exposure / cam.gain to the
            # applied numbers, so read those back.
            with state_lock:
                if "exposure" in allowed:
                    state.camera_exposure = int(getattr(cam, "exposure",
                                                        state.camera_exposure))
                if "gain" in allowed:
                    state.camera_gain = int(getattr(cam, "gain",
                                                    state.camera_gain))
        elif not depth_changed:
            raise HTTPException(503, "No active camera")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Camera settings failed: {e}")

    # Persist what was APPLIED, not what was asked for, so a camera restart comes
    # back with the settings the operator is actually looking at.
    #
    # This was the actual bit-depth bug: only `bit_depth` was ever written, so
    # _start_all_devices read back `cfg.get("exposure", 100)` / `cfg.get("gain",
    # 0)` and a depth change silently reset the camera to 100us / gain 0. At gain
    # 0 that is a black stream, which is what made a depth switch look like a
    # dead sensor. Persisting AFTER the readback above means a value the camera
    # clamped is stored clamped, not as the unachievable request.
    #
    # Gated on a real camera: VideoLoader.set_settings is a no-op (fps comes
    # from the file), so persisting through it would write a video's inert
    # settings into the camera's config.
    if cam is not None and hasattr(cam, "set_settings") and not hasattr(cam, "restart"):
        cfg = _load_config()
        cc = cfg.setdefault("camera", {})
        for attr, key in (("exposure", "exposure"), ("gain", "gain"),
                          ("width", "width"), ("height", "height")):
            val = getattr(cam, attr, None)
            if val is not None:
                cc[key] = int(val) if key in ("exposure", "gain", "width", "height") else val
        _save_config(cfg)

    rescaled = False
    if depth_changed:
        depth = 12 if int(data["bit_depth"]) == 12 else 8
        # Thresholds and mask bounds are in native units, so 8 <-> 12 is a change
        # of UNITS: rescale them or a threshold of 128 silently becomes 128/4095
        # and every gate stays open. Done here rather than asked about , the
        # switch implies it.
        rescaled = _filter_pipeline.set_bit_depth(depth)
        cfg = _load_config()
        cfg.setdefault("camera", {})["bit_depth"] = depth
        _save_config(cfg)
        # Restart so the camera is actually reopened at the new depth. The
        # video source (if one is loaded) is not a camera and is left alone.
        if _camera_thread is not None and hasattr(_camera_thread, "set_settings") \
                and not hasattr(_camera_thread, "restart"):
            _start_all_devices()
        with state_lock:
            state.camera_bit_depth = depth
    return {"ok": True, "applied": allowed, "bit_depth": data.get("bit_depth"),
            "rescaled": rescaled, "restarted": depth_changed}

# ── Filters ─────────────────────────────────────────────────────
@app.get("/api/filters")
async def get_filters():
    return {"filters": _filter_pipeline.as_list(),
            "order": _filter_pipeline.order,
            # The active depth, so the client scales its plots and spin boxes to
            # the same range the server uses. Published from the pipeline (which
            # set_bit_depth moves) rather than from the camera, so the UI is
            # right even with no camera attached.
            "bit_depth": _filter_pipeline.bit_depth,
            # What cv2.THRESH_OTSU last chose, so the Threshold card can offer
            # "use 2056" instead of the operator eyeballing the histogram.
            # NATIVE units , cv2 computed it at the frame's own scale, so at
            # 12-bit this is a 0..4095 value and is usable as-is.
            "otsu_value": _filter_pipeline.otsu_value}

@app.post("/api/filters/order")
async def set_filter_order(order: list[str]):
    _filter_pipeline.set_order(order)
    return {"ok": True, "order": _filter_pipeline.order}

@app.post("/api/filters/set")
async def set_filter(data: dict):
    """{name, enabled, params, scope} , enable/disable + live params + scope."""
    name = data.get("name", "")
    if not name:
        raise HTTPException(400, "name is required")
    # Reject enabling a filter that cannot run at the active depth, with the
    # reason. Doing this here rather than letting it through means the operator
    # gets a 400 naming the cause instead of a filter that is "on", listed in
    # the UI, and silently does nothing because apply() swallowed the per-frame
    # exception (which is exactly how it used to behave).
    if data.get("enabled") and name in NEEDS_8BIT and _filter_pipeline.bit_depth == 12:
        label = _filter_pipeline.get(name).get("label", name)
        raise HTTPException(400, f"{label} is unavailable at 12-bit capture: OpenCV's "
                                "underlying call rejects 16-bit input. Switch to 8-bit to use it.")
    try:
        _filter_pipeline.set(name, bool(data.get("enabled")),
                             data.get("params") or {}, data.get("scope"))
    except KeyError as e:
        raise HTTPException(400, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    # A filter that has just been switched back on must not inherit the peak it
    # reached under the previous configuration, or the panel presents a stale
    # worst case as the current one. The internal name is what the timing row
    # is keyed on, not the display label.
    if data.get("enabled"):
        timings.reset_row("Filters", name)
    f = _filter_pipeline.get(data.get("name", ""))
    return {"ok": True, "filter": {k: f[k] for k in ("name", "enabled", "params", "scope")}}

# ── Histogram ROI (Qt pre-processing parity) ────────────────────
# Per server session, like the trackers: it is not saved to config.json, so a
# restart starts with no ROI (and every roi-scoped filter acting globally).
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
    # Filters with scope == "roi" apply inside the ROI; everything else stays
    # global. Which is which is per-filter state, not a hardcoded set.
    get_pipeline().roi = tuple(_histogram_roi)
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

# ── Optics: objective magnification and its µm/px ───────────────
# A system setting (which objective is on the scope), so it lives in the root
# config.json and survives restarts. Calibrations are per magnification; one
# that has not been measured yet is null.
MAGNIFICATIONS = ("40x", "20x", "10x", "4x")
# Measured as <um> / <px> (a known length over the pixels it spans); kept as
# fractions so the calibration is the measurement, not a rounded decimal.
_OPTICS_DEFAULT = {"magnification": "20x",
                   "um_per_px": {"40x": 150 / 1737, "20x": 250 / 1451,
                                 "10x": 500 / 1450, "4x": 1000 / 1154}}

def _optics() -> dict:
    """The saved optics merged over the defaults, for every magnification."""
    saved = _load_config().get("optics")
    saved = saved if isinstance(saved, dict) else {}
    cal = dict(_OPTICS_DEFAULT["um_per_px"])
    for mag, v in (saved.get("um_per_px") or {}).items():
        if mag in cal:
            try:
                cal[mag] = float(v) if v is not None and float(v) > 0 else None
            except (TypeError, ValueError):
                pass
    mag = saved.get("magnification")
    if mag not in MAGNIFICATIONS:
        mag = _OPTICS_DEFAULT["magnification"]
    return {"magnification": mag, "um_per_px": cal,
            "current_um_per_px": cal[mag], "magnifications": list(MAGNIFICATIONS)}

@app.get("/api/optics")
async def get_optics():
    return await asyncio.to_thread(_optics)

@app.post("/api/optics")
async def set_optics(data: dict):
    """Select a magnification and/or set calibrations: {magnification?,
    um_per_px?: {"20x": 0.53, "4x": null}}. A null (or empty) value clears it."""
    mag = data.get("magnification")
    if mag is not None and mag not in MAGNIFICATIONS:
        raise HTTPException(400, f"magnification must be one of {', '.join(MAGNIFICATIONS)}")
    updates = {}
    for k, v in (data.get("um_per_px") or {}).items():
        if k not in MAGNIFICATIONS:
            raise HTTPException(400, f"unknown magnification {k!r}")
        if v is None or v == "":
            updates[k] = None
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise HTTPException(400, f"µm/px for {k} must be a number")
        if not (math.isfinite(v) and v > 0):
            raise HTTPException(400, f"µm/px for {k} must be greater than 0")
        updates[k] = v

    # A recording's manifest and a characterization's results state one um/px
    # for the whole run, so the objective in use cannot change under it.
    cur = await asyncio.to_thread(_optics)
    in_use = mag or cur["magnification"]
    changes_current = (in_use != cur["magnification"]
                       or (cur["magnification"] in updates
                           and updates[cur["magnification"]] != cur["um_per_px"][cur["magnification"]]))
    if changes_current and (_record_session is not None or _lhs_runner.running):
        raise HTTPException(409, "The magnification or its um/px cannot change while "
                                 "recording or while a characterization is running")

    def write():
        cur = _optics()
        cfg = _load_config()
        cfg["optics"] = {"magnification": mag or cur["magnification"],
                         "um_per_px": {**cur["um_per_px"], **updates}}
        _save_config(cfg)
        return _optics()
    result = await asyncio.to_thread(write)
    _tracker_engine.set_um_per_px(result["current_um_per_px"])
    return result

# ── Scripts ─────────────────────────────────────────────────────
SCRIPTS_DIR = ROOT / "scripts"

@app.get("/api/scripts")
async def get_scripts():
    # Metadata only. This used to open, json-parse and validate EVERY script on
    # each call, and the list is re-fetched every time the Scripts tab is
    # opened , that read+parse of the whole folder is what the "~0.5 s to switch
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
    unbound = script_vars(commands)
    if unbound:
        raise HTTPException(400, f"Script uses variables ({', '.join(unbound)}); "
                                 "run it from Array-wise automatic mode")
    async def _run():
        global _current_script
        if _script_engine.running:
            with state_lock:
                state.last_error = "Script already running"
            return
        _current_script = name
        try:
            await _script_engine.run(commands)
        except ScriptError as e:
            with state_lock:
                state.last_error = str(e)
        finally:
            _current_script = None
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
    wake = lambda: receive(None)        # noqa: E731  Ctrl+C: end the wait below
    bus.on("log", receive)
    bus.on("shutdown", wake)
    try:
        for entry in log_history(250): await websocket.send_json(entry)
        while not _stopping:
            entry = await queue.get()
            if entry is not None: await websocket.send_json(entry)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        bus.off("log", receive)
        bus.off("shutdown", wake)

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
    return {"ok": True}

@app.post("/api/trackers/{name}/reset")
async def reset_tracker(name: str):
    t = _tracker_engine.get_tracker(name)
    if not t:
        raise HTTPException(404, f"Tracker '{name}' not found")
    t.reset_state()
    return {"ok": True}

@app.get("/api/trackers/{name}/walls")
async def tracker_walls(name: str):
    """What the channel-wall detection saw, and why each method worked or did
    not. Backs the tracker pane's "Show wall detection" overlay."""
    t = _tracker_engine.get_tracker(name)
    if not t:
        raise HTTPException(404, f"Tracker '{name}' not found")
    with _tracker_engine._lock:
        return json_safe(t.wall_debug())


@app.post("/api/trackers/{name}/recalibrate")
async def recalibrate_tracker(name: str, snap: bool = False):
    """Fit the tracker's gates to the detected channel walls (the Fit button).

    Optional and never automatic. An array's channel is the four-sided polygon
    its two drawn gates make, rectified as drawn; this snaps those gates to the
    detected walls, which can be wrong on a busy frame, so the operator asks for
    it and can see what it did ("Show wall detection"). A miss leaves the gates
    exactly as drawn.

    P25: a LINE gate gets the same treatment, rewritten in place to span the
    walls and sit square to the flow. Moving one without being asked would
    change what is being measured, so it is never automatic either.
    """
    t = _tracker_engine.get_tracker(name)
    if not t:
        raise HTTPException(404, f"Tracker '{name}' not found")
    # P7B: calibrate on the frame the operator is looking at, which is what the
    # tracker itself now uses. This fetched the pre-filter stash, matching the
    # deleted `_scene_frame`; both were the same stale assumption.
    from .state import get_latest_frame
    raw = get_latest_frame()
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
        while not _stopping:
            sequence += 1
            frames = _tracker_engine.telemetry(cursors)
            for frame in frames:
                cursors[frame["name"]] = frame["total"]
            # Strict JSON: a NaN in a measurement would make the browser drop
            # the whole tick (JSON.parse rejects it), freezing the contours.
            # `stage` rides along: the Array-wise preview follows it at this rate.
            await websocket.send_text(dumps_strict({
                "seq": sequence, "trackers": frames,
                "stage": {**_grid_position(), "cell": _grid.cell if _grid.busy else None}}))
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

    P21: each recording is its own timestamped FOLDER holding two videos:
    `raw.mkv` (unfiltered, FFV1 lossless) and `processed.mkv` (filter chain with
    the ROI drawn on). Before, everything landed loose in recordings/ under one
    operator-chosen name, so two recordings with the same name overwrote each
    other.
    """
    data = data or {}
    if get_latest_frame() is None:
        raise HTTPException(503, "No camera frame available")
    if state.recording or state.record_draining:
        raise HTTPException(409, "Already recording" if state.recording
                            else "Previous recording is still encoding")
    parent = _resolve_output_dir(data.get("output_dir"))
    # A supplied name is the session folder's stem and never a path: the place
    # it lands is chosen by `output_dir` alone.
    raw_name = str(data.get("save_location") or "").strip()
    stem = Path(raw_name).stem if raw_name else "recording"
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._") or "recording"
    return await _start_recording(data, _unique_session_dir(parent, stem))


def _resolve_output_dir(raw) -> Path:
    """The folder a recording's session folder is created in.

    Blank means the default, recordings/ beside the app. Anything else is the
    operator's choice (typed or picked with the native dialog), absolute or
    relative to the app folder. It is created if it does not exist yet, and a
    folder that cannot be written to is refused here with a clear message,
    rather than failing later inside the encoder with a half-started session.
    """
    text = str(raw or "").strip().strip('"')
    if not text:
        parent = RECORDINGS_DIR
    else:
        if "\0" in text:
            raise HTTPException(400, "Output folder is not a valid path")
        parent = Path(text).expanduser()
        if not parent.is_absolute():
            parent = ROOT / parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(400, f"Cannot use output folder {str(parent)!r}: {exc.strerror or exc}")
    if not parent.is_dir():
        raise HTTPException(400, f"Output folder {str(parent)!r} is not a folder")
    if not os.access(parent, os.W_OK):
        raise HTTPException(400, f"Output folder {str(parent)!r} is not writable")
    return parent.resolve()


def _unique_session_dir(parent: Path, stem: str) -> Path:
    """`parent/stem_<timestamp>`, suffixed if that second is already taken."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    session = parent / f"{stem}_{stamp}"
    suffix = 1
    while session.exists():          # same name twice in the same second
        session = parent / f"{stem}_{stamp}-{suffix}"
        suffix += 1
    return session


async def _start_recording(data: dict, session: Path) -> dict:
    """Start recording into `session`, a folder that must not exist yet.

    The body of POST /api/record/start, minus choosing the folder. The route
    forces sessions under recordings/; in-process callers that own their own
    layout (the One-Offs runners) pass an explicit folder instead.
    """
    data = data or {}
    frame = get_latest_frame()
    if frame is None:
        raise HTTPException(503, "No camera frame available")
    if state.recording or state.record_draining:
        raise HTTPException(409, "Already recording" if state.recording
                            else "Previous recording is still encoding")
    # One or the other: a run that is cutting clips owns the recorder. An idle
    # manual session only holds a spare armed clip, which is let go here.
    if state.rec_clip is not None or _grid.recording_clips:
        raise HTTPException(409, "Array-wise split recording is running; stop it first")
    await _grid.end_manual_session()
    h, w = frame.shape[:2]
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
    global _overlay_scale
    try:
        sc = data.get("overlay_scale")
        _overlay_scale = [float(sc[0]), float(sc[1])] if sc else None
    except (TypeError, ValueError, IndexError):
        _overlay_scale = None
    settings = _validate(data.get("encoder_settings") or {})
    # processed.mkv is the operator view, so an encoder this ffmpeg cannot run
    # with these settings is replaced rather than allowed to kill the session.
    # The check is a real test encode of the same command line the recording
    # will use: "hevc_nvenc is listed" and even "a bare hevc_nvenc encode runs"
    # both passed on a build that then rejected the recording's own options
    # ("Unrecognized option 'spatial_aq'"). The swap is logged once and the
    # manifest's per-output `encoder` reports what was actually used.
    encoder_fallback = None
    if not ENCODERS[settings["encoder"]]["sw"]:
        ok, why = await asyncio.to_thread(_encoder_runs, settings)
        if not ok:
            encoder_fallback = {"requested": settings["encoder"], "used": "libx264",
                                "reason": why}
            settings["encoder"] = "libx264"
            _warn_fallback(encoder_fallback)
    raw_settings = dict(settings)
    # The raw file is the reference: lossless and never affected by whichever
    # encoder the operator chose for the processed one.
    raw_settings.update({"encoder": "ffv1", "bit_depth": "source"})
    # `is16` describes the RAW output, so it must follow the CAMERA's depth, not
    # the recording request's. It used to be `bit_depth == 12 and ...`, which
    # meant asking for an 8-bit processed recording while the camera streamed
    # 12-bit produced an 8-bit raw.mkv , the science copy silently lost four bits
    # per pixel. Recorded at 12-bit with the processed file at 8-bit is a
    # legitimate and supported combination, and this is the fix for it.
    #
    # `state.camera_bit_depth` is what the camera actually negotiated (read back
    # from the device, not inferred from the request). get_raw16_frame() is the
    # belt-and-braces check: if the camera is 12-bit we must actually be holding
    # 16-bit frames, and if we are not, claiming otherwise would write a file
    # that is not what the manifest says it is.
    is16 = state.camera_bit_depth == 12 and get_raw16_frame() is not None
    spool_limit = int(data.get("spool_limit_bytes") or 0)
    # PHASE 3: which spool buffers the session. "ram" is the default because the
    # disk round-trip is what starved the raw feed; "disk" stays selectable so the
    # two can be compared on the same live camera, which is the only honest way to
    # confirm the disk was the bottleneck rather than assuming it.
    spool_backend = (data.get("spool_backend") or "ram")
    if spool_backend not in SPOOL_BACKENDS:
        raise HTTPException(400, f"spool_backend must be one of {SPOOL_BACKENDS}")
    # PHASE 3: which LOSSLESS codec writes raw.mkv. Both options are verified
    # bit-exact against the source frames; they differ only in speed, and
    # libx264 -qp 0 ultrafast measured 694 fps against FFV1's 452-487 on real
    # camera data under pipeline load. raw.mkv is never allowed to be lossy --
    # the point of this parameter is to trade formats, not fidelity.
    raw_codec = (data.get("raw_codec") or "ffv1")
    if raw_codec not in RAW_CODECS:
        raise HTTPException(400, f"raw_codec must be one of {RAW_CODECS}")

    global _raw_saver, _proc_saver, _record_session, _record_meta
    for old in (_raw_saver, _proc_saver):
        if old is not None:
            old.stop()
    _raw_saver = _proc_saver = None
    # The recording rate is enforced against the SOURCE index, so the camera's
    # own rate is required. state.fps_nominal is the configured capture rate;
    # fps_measured is what the camera is actually delivering, which is the one
    # that matters , recording 30 fps from a camera running at 25 would be a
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
                                limit_bytes=spool_limit,
                                spool_backend=spool_backend,
                                raw_codec=raw_codec):
            err = _raw_saver.error
            _raw_saver = None
            raise HTTPException(500, err or "raw encoder failed to start")
        started["raw"] = str(session / "raw.mkv")
    proc_fps = 30.0 if (src_fps <= 0 or src_fps >= 30.0) else src_fps
    from .filters import reset_rec_filt_clock
    reset_rec_filt_clock(proc_fps)
    _proc_saver = VideoSaver("processed")
    # Option B: processed.mkv is the visual operator reference video, sampled
    # and encoded at 30 fps (or min(30, src_fps)). Target FPS from the UI / nominal
    # sets raw.mkv and data.csv at full capture speed (565+ fps).
    _proc_saver.rec_mode = "bgr24" 
    _proc_saver.set_fps(proc_fps, proc_fps)
    if not _proc_saver.start(session / "processed.mkv", fps=proc_fps, width=w, height=h,
                             is_16bit=False, settings=settings,
                             spool_dir=session / ".spool_processed",
                             limit_bytes=spool_limit,
                             spool_backend=spool_backend):
        err = _proc_saver.error
        _proc_saver = None
        # Last line of defence behind the test encode: the raw file is the
        # science copy, so a processed encoder that still will not start is
        # swapped for libx264 instead of taking raw.mkv down with it.
        if settings["encoder"] != "libx264":
            encoder_fallback = {"requested": settings["encoder"], "used": "libx264",
                                "reason": err}
            settings["encoder"] = "libx264"
            _warn_fallback(encoder_fallback)
            _proc_saver = VideoSaver("processed")
            _proc_saver.rec_mode = "bgr24"
            _proc_saver.set_fps(proc_fps, proc_fps)
            if not _proc_saver.start(session / "processed.mkv", fps=proc_fps, width=w,
                                     height=h, is_16bit=False, settings=settings,
                                     spool_dir=session / ".spool_processed",
                                     limit_bytes=spool_limit,
                                     spool_backend=spool_backend):
                err = _proc_saver.error
                _proc_saver = None
        if _proc_saver is None:
            if _raw_saver is not None:
                await asyncio.to_thread(_raw_saver.stop)
                _raw_saver = None
            raise HTTPException(500, err or "processed encoder failed to start")
    started["processed"] = str(session / "processed.mkv")

    # P7H: clear the recorder feeds BEFORE any producer is switched on. The order
    # is load-bearing: with `state.recording` set first, a frame could be enqueued
    # to the raw feed and then wiped by the reset below, while the filter thread --
    # which had already taken that same frame from Q_raw -- went on to enqueue its
    # FILTERED copy. The result was a processed.mkv whose first frame cited a
    # source frame that raw.mkv and data.csv had never seen. Resetting first means
    # no producer is running, so nothing can arrive mid-clear.
    rec_feed_reset()
    global _rec_first_source
    _rec_first_source = None
    # P7I: start the thread BEFORE the producers are switched on. It simply spins
    # on two empty queues until frames arrive, but starting it afterwards meant
    # every frame captured in the gap -- plus its thread-start latency -- piled
    # into the feed before anything drained it. At 12-bit full height that burst
    # reached 171 frames (~800 MB of 768) and refused 13 before the first frame
    # was ever written.
    start_recording_thread()
    with state_lock:
        # A crashed finalize must not leak into the next session as
        # "already stopping": its task reference and the session globals are
        # per-session state, cleared here before the new session is armed.
        global _record_finalize_task, _record_session, _record_meta
        _record_finalize_task = None
        _record_session = None
        _record_meta = None
        state.recording = True
        state.record_progress = 0.0
        state.record_captured = 0
        # The CSV progress marker is per session. Leaving the previous
        # session's value in place would let the processed thread pass the
        # wait immediately for frames from a session whose CSV was never
        # written.
        state.rec_csv_max_frame = 0
        state.record_draining = False
    # P21: per-frame CSV alongside the video, with the current self-describing
    # column names. Nothing reads these yet, so the old Qt names were habit.
    global _datalogger
    csv_path = str(session / "data.csv")
    _datalogger = DataLogger(csv_path, _stage, _filter_pipeline, _tracker_engine,
                             state, state_lock)
    # P7H: the frame subscription is gone. The recording thread calls
    # `_datalogger.on_frame` directly off the CAPTURE feed, so data.csv logs at
    # true source rate; as a bus subscriber it saw the FILTERED broadcast and
    # silently missed every frame the filter pool dropped.
    bus.on("command", _datalogger.on_command)
    _record_session = session
    _record_meta = {"fps": fps, "bit_depth": bit_depth, "is16": is16,
                    "camera_bit_depth": state.camera_bit_depth,
                    "draw_roi": draw_roi, "settings": settings,
                    "raw_settings": raw_settings, "size": [w, h],
                    "started": time.time(), "spool_limit_bytes": spool_limit,
                    "encoder_fallback": encoder_fallback,
                    "overlay_scale": _overlay_scale,
                    "optics": _optics(),
                    # Every tracker as configured when recording started: gates
                    # (the channel width), threshold, polarity and the depth the
                    # operator entered, which the flow rate needs and a video
                    # cannot supply.
                    "trackers": _tracker_engine.as_dict(),
                    # P7H: pool drops at the moment recording started, so the
                    # stop can report the DELTA. raw.mkv and data.csv are fed
                    # straight from the capture thread and are therefore
                    # lossless. processed.mkv is not: it comes from the filter
                    # thread, and a frame dropped in the single-slot Q_raw before
                    # ingest_frame ever ran has no filtered version to record.
                    # That is the 7C drop-oldest design doing its job, so the two
                    # files legitimately differ -- but the size of the difference
                    # has to be stated here rather than left for a reader to
                    # discover by counting.
                    "pool_drops_at_start": {
                        "raw": state.pool_drops_raw,
                        "filtered": state.pool_drops_filtered,
                    }}
    _optics_now = _record_meta["optics"]
    _datalogger.on_command({"type": "record_start", "session": str(session), "fps": fps,
                            "magnification": _optics_now["magnification"],
                            "um_per_px": _optics_now["current_um_per_px"],
                            "measured_fps": state.fps_measured, "bit_depth": bit_depth,
                            "raw_encoder": "ffv1",
                            "processed_encoder": settings["encoder"]})
    if _session_logger:
        await asyncio.to_thread(_session_logger.log_event, "record_start", {
            "session": str(session), "size": f"{w}x{h}", "fps": fps,
            "bit_depth": bit_depth, "processed_encoder": settings["encoder"]})
    return {"ok": True, "session": str(session), "files": started, "csv": csv_path,
            "frames_csv": _datalogger.frames_path, "hardware_csv": _datalogger.hardware_path,
            "events": _datalogger.events_path, "fps": fps, "bit_depth": bit_depth,
            "raw_saved": save_raw, "draw_roi": draw_roi,
            "encoder_settings": settings}


@app.get("/api/record/debug")
async def record_debug():
    """Live per-output recorder state: spool depth, feeder liveness, ffmpeg pid.

    A stalled output is otherwise indistinguishable from a slow one -- the
    status line reports frames captured either way. This exists so "is it
    running?" is answerable without attaching a debugger to the server.
    """
    return {"outputs": [s.debug() for s in (_raw_saver, _proc_saver)
                        if s is not None],
            "feeds": rec_feed_stats(),
            "recording": state.recording,
            "draining": state.record_draining}


@app.post("/api/record/stop")
async def record_stop():
    """Stop capturing, then WAIT for the backlog to encode.

    P21: the old version closed ffmpeg's stdin the instant Stop was pressed, so
    every frame still queued was thrown away. Stop now means "this recording is
    complete", and the response is only sent once both spools have drained and
    ffmpeg has finalised the containers. `state.record_draining` is what the UI
    disables Record against, so a second session cannot start mid-write.

    The finalisation runs as an INDEPENDENT task, not as this request's own
    call stack. Starlette cancels a request's task when its client disconnects
    -- and a Stop request takes minutes to return, so it is exposed to that for
    minutes. A cancelled request task used to strand the pipeline exactly here:
    `record_draining` stayed True forever, `saver.stop()` never ran, and both
    ffmpeg children sat blocked on stdin EOF holding finished-but-unfinalised
    containers. (Diagnosed live: py-spy showed the feeders parked in
    RamSpool.get() and NO thread anywhere in the stop sequence.) The finalize
    task now survives the request that triggered it, and a repeat call while
    one is running awaits the SAME task rather than starting a rival pass.
    """
    global _record_finalize_task
    if _record_finalize_task is not None and not _record_finalize_task.done():
        return await _record_finalize_task
    _record_finalize_task = asyncio.create_task(_finalize_recording())
    try:
        return await _record_finalize_task
    except asyncio.CancelledError:
        # This request died (client disconnect); the finalize task carries on
        # and clears record_draining when it finishes. Raising keeps FastAPI's
        # disconnect bookkeeping happy without re-running anything.
        raise


async def _finalize_recording():
    """The actual stop sequence, owned by no HTTP request. See record_stop.

    A task that nobody awaits prints NOTHING when it dies: this one died once
    between the recorder-thread join and saver.stop() and the only symptoms
    were a missing manifest and draining stuck True -- the traceback went to
    the task-exception machinery and was never read. Wrapped so a crash is
    loud, carries a traceback, and still surfaces to the stop caller.
    """
    try:
        return await _finalize_recording_inner()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        print(f"[record] FINALIZE CRASHED: {e}\n{tb}", flush=True)
        try:
            if _datalogger is not None:
                _datalogger.on_command({"type": "finalize_error",
                                        "error": str(e), "traceback": tb})
        except Exception:
            pass
        state.record_draining = False
        return {"ok": False, "frames": 0,
                "error": f"finalize crashed: {e}", "failures": {"finalize": str(e)}}


async def _finalize_recording_inner():
    """The stop sequence proper: stop the producers, drain, close the savers,
    write the manifest. Wrapped by _finalize_recording so a crash is loud."""
    global _raw_saver, _proc_saver, _datalogger, _record_session, _record_meta
    if not state.recording and not state.record_draining \
            and _raw_saver is None and _proc_saver is None:
        # A crashed finalize leaves the savers alive and the session globals
        # set; a repeat stop must RE-run finalize on that debris, not
        # short-circuit here and strand the session without a manifest.
        return {"ok": True, "frames": 0}
    with state_lock:
        state.recording = False
        state.record_draining = True
        # P7H/P7I: snapshot the pool counters HERE, at the instant the producers
        # stop -- not when the manifest is written, and not after the drain.
        # Later is worse, not better: the capture thread keeps grabbing through
        # the whole settle-and-drain, so a late read counts drops for frames that
        # were never going to be recorded and reports a shortfall smaller than the
        # real one. Earlier is under-counting by a frame or two still in Q_raw.
        # The checks bracket the truth on both sides rather than pretending the
        # boundary is exact.
        if _record_meta is not None:
            # Read the pool DIRECTLY, not `state.pool_drops_raw`. That field is
            # only refreshed inside the capture thread's 0.5 s fps-publish block,
            # so it can be up to half a second stale -- which at 586 fps is ~293
            # frames, and made processed.mkv's shortfall disagree with the drop
            # count by 10. The manifest wants the count at THIS instant.
            from .state import Q_raw as _qraw
            _record_meta["pool_drops_at_stop"] = {
                "raw": _qraw.drops,
                "filtered": state.pool_drops_filtered,
            }
    savers = [s for s in (_raw_saver, _proc_saver) if s is not None]
    # P7H: the producers are already stopped (state.recording is False above), so
    # the recording thread can be joined and its feeds fully drained BEFORE the
    # savers are stopped. The other order would close the spools while frames
    # were still arriving, and every one of those would be silently lost.
    await asyncio.to_thread(stop_recording_thread)
    # P7H/P7I: snapshot the pool counters AFTER the recorder feeds are fully
    # drained, not when the manifest is written and not at the instant
    # recording=False. The capture thread keeps grabbing throughout, so a frame
    # still sitting in Q_raw when the operator pressed Stop is overwritten some
    # time later -- and that drop is exactly one of the frames missing from
    # processed.mkv. Reading the counter too early under-counts them, and the
    # manifest then claims processed.mkv is short by more frames than the
    # pipeline is recorded as having dropped. By the time both feeds are empty,
    # every drop that can affect this recording has already happened.
    if _record_meta is not None:
        _record_meta["pool_drops_at_stop"] = {
            "raw": state.pool_drops_raw,
            "filtered": state.pool_drops_filtered,
        }
    # `stop()` drains the spool, then closes stdin and waits for ffmpeg. It is
    # blocking (seconds to minutes of backlog), so it runs off the event loop.
    for s in savers:
        await asyncio.to_thread(s.stop)
    # Counters are read AFTER the drain, not before. Reading them first reported
    # a `captured` figure taken while the queue still held frames, so the
    # response claimed fewer frames were captured than were actually written ,
    # the manifest and the API response disagreed with the files on disk, and a
    # recording that lost nothing was reported as lossy.
    stats = {s.name: s.stats() for s in savers}
    frames = max([st.get("captured", 0) for st in stats.values()] or [0])
    # PHASE 1: the FEED refusals, read here at the last possible moment.
    # `outputs[*].dropped` counts only frames lost at the spool's disk cap, which
    # is essentially never reached. The frames actually lost in a session are the
    # ones `rec_feed_put` REFUSED when a feed hit its byte bound, and those live
    # in `_rec_feed_full` -- a different counter that never reached the stop
    # response. recordings/400fps_test_20261001-180359 refused 14257 of 19243
    # frames and still reported no_frames_dropped: true.
    feeds = rec_feed_stats()
    refused = int(feeds.get("raw_full", 0) or 0) + int(feeds.get("filtered_full", 0) or 0)
    # Per-FEED attribution, not the sum on every output. `raw_full` and
    # `filtered_full` count two different queues: raw is fed from the capture
    # thread and filtered from the filter thread, so only the second can ever be
    # refused in a normal session. Attributing the sum to both made raw.mkv
    # report 13622 refused frames when it had refused none -- the same class of
    # bug as the 14257 that started this: a loss figure that does not describe
    # the thing it is attached to.
    for name, st in stats.items():
        own = "filtered" if name == "processed" else name
        st["feeds_refused"] = int(feeds.get(f"{own}_full", 0) or 0)
        st["other_feeds_refused"] = refused - st["feeds_refused"]
    # Now that ffmpeg has exited, the frame-index sidecars are safe to write:
    # doing it inside stop() would race the feeder thread still draining.
    for s in savers:
        try:
            s.write_sidecars(_record_session)
        except Exception as e:
            print(f"[record] sidecar error: {e}")
    # A recording that produced no video is a FAILED recording, not a successful
    # one. The response used to be unconditionally ok:True, which made the UI print
    # "lossless" for a session whose .mkv files did not exist: the ffmpeg child had
    # died at launch and every frame went only to the on-disk spool.
    #
    # Computed BEFORE the datalogger is closed, because the close summary needs
    # it: `failures` is what distinguishes a clean operator stop from an encoder
    # dying, and that distinction belongs in the session's own events file.
    failures = {name: st.get("error") for name, st in stats.items()
                if st.get("error") or (frames > 0 and st.get("written", 0) == 0)}
    rows = 0
    datalogger_stats = {}
    if _datalogger is not None:
        try:
            bus.off("command", _datalogger.on_command)
            datalogger_stats = {
                "frame_rows": _datalogger.frame_rows_written,
                "hardware_rows": _datalogger.hardware_rows_written,
                "events": _datalogger._events_written,
            }
            _datalogger.close({"frames": frames, "rows": _datalogger.rows_written,
                               "frame_rows": _datalogger.frame_rows_written,
                               "hardware_rows": _datalogger.hardware_rows_written,
                               "ok": not failures, "failures": failures,
                               "reason": "error" if failures else "stop"})
            rows = _datalogger.rows_written
        except Exception as e:
            print(f"[datalogger] close error: {e}")
        _datalogger = None
    manifest = None
    if _record_session is not None:
        manifest = _write_manifest(_record_session, _record_meta, stats, rows,
                                   refused=refused, datalogger_stats=datalogger_stats)
    with state_lock:
        state.record_draining = False
        state.record_backlog = 0
        state.record_captured = frames
        state.record_progress = float(frames)
    _raw_saver = _proc_saver = None
    if _session_logger:
        await asyncio.to_thread(_session_logger.log_event, "record_stop",
                                {"frames": frames, "rows": rows, "failures": failures, **datalogger_stats})
    resp = {"ok": not failures, "frames": frames, "csv_rows": rows, "outputs": stats,
            "manifest": manifest, "failures": failures,
            # PHASE 1: surfaced at the top level because this is the number the UI
            # shows, and it is the number that was wrong.
            "feeds_refused": refused,
            "no_frames_dropped": not failures and refused == 0
            and all(st.get("dropped", 0) == 0 for st in stats.values()),
            "session": str(_record_session) if _record_session else None,
            **datalogger_stats}
    if failures:
        resp["error"] = ("recording produced no video: " + "; ".join(
            f"{n}: {e or 'encoder wrote 0 frames'}" for n, e in failures.items()))
        print(f"[record] FAILED: {resp['error']}", flush=True)
    return resp


def _write_manifest(session, meta, stats, rows, refused: int = 0, datalogger_stats: dict | None = None) -> str:
    """A recording that can explain itself: what was captured, how it was encoded
    as ACTUALLY used (not as requested , the old code could silently fall back to
    x264), and whether any frame was lost.

    `refused` is the recorder FEED's refusal count. It is passed in rather than
    re-read here because the manifest is written after the drain, by which point
    the counters still read correctly but the reason to pass them explicitly is
    that a future caller could snapshot at the wrong moment -- exactly the bug
    `pool_drops_at_stop` exists to document.
    """
    manifest = {
        "schema_version": 3,
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "session": str(session),
        "size": (meta or {}).get("size"),
        "fps": (meta or {}).get("fps"),
        "bit_depth": (meta or {}).get("bit_depth"),
        # What the CAMERA was streaming, which is what raw.mkv contains. A
        # 12-bit session recorded with an 8-bit processed encoder reports
        # bit_depth 8 / raw_16bit true: the request and the file disagree, and
        # saying so is the whole point of a manifest.
        "camera_bit_depth": (meta or {}).get("camera_bit_depth"),
        "raw_16bit": (meta or {}).get("is16"),
        "roi_drawn_on_processed": (meta or {}).get("draw_roi"),
        # Frame px per CSS px the overlay was drawn at (the operator's view at
        # record start); null means the 1560 px default view was assumed.
        "overlay_scale": (meta or {}).get("overlay_scale"),
        # The objective and its calibration at record start. um_per_px is null
        # when that magnification has not been calibrated.
        "magnification": ((meta or {}).get("optics") or {}).get("magnification"),
        "um_per_px": ((meta or {}).get("optics") or {}).get("current_um_per_px"),
        # data.csv and the videos are in px; um/px converts them. Depth is per
        # tracker, and the channel width is its gates' length.
        "trackers": (meta or {}).get("trackers"),
        "outputs": stats,
        "csv_rows": rows,
        "frame_rows": (datalogger_stats or {}).get("frame_rows", rows),
        "hardware_rows": (datalogger_stats or {}).get("hardware_rows", 0),
        # P7H: the recorder's own feed health. A non-zero *_full means the
        # recording thread could not keep up with capture and frames were
        # refused at the queue bound -- real loss, and it must be visible here
        # rather than inferred from a row-count mismatch.
        "recording_feeds": rec_feed_stats(),
        # Option B: processed.mkv is an operator reference visual video
        # sampled at 30 fps; raw.mkv captures 100% of frames at full sensor speed.
        "processed_mode": "sampled_30fps",
        # P7H: how many frames the pipeline lost to drop-oldest DURING this
        # session. `raw` is the capture->filter hop, so it is also the number of
        # frames for which no filtered version ever existed and which are
        # therefore absent from processed.mkv. raw.mkv and data.csv are not
        # affected: they are fed directly by the capture thread.
        "pipeline_drops_during_session": {
            "raw_pool": ((meta or {}).get("pool_drops_at_stop", {}) or {}).get("raw", 0)
            - ((meta or {}).get("pool_drops_at_start", {}) or {}).get("raw", 0),
            "filtered_pool":
                ((meta or {}).get("pool_drops_at_stop", {}) or {}).get("filtered", 0)
                - ((meta or {}).get("pool_drops_at_start", {}) or {}).get("filtered", 0),
        },
        "total_dropped": sum(st.get("dropped", 0) for st in stats.values())
        + int(refused),
        # PHASE 1: `no_frames_dropped` now includes the FEED refusals, not just
        # the spool's disk-cap losses. It asserted `true` for
        # recordings/400fps_test_20261001-180359, which refused 14257 of 19243
        # captured frames -- the key was answering a question nobody was asking
        # while the one everybody was asking went unanswered next to it in
        # `recording_feeds`. A manifest that says "no frames dropped" now means
        # it.
        "feeds_refused": refused,
        # "no_frames_dropped" is what this key ALWAYS meant. It said nothing about
        # the codec: recordings/test_20260930-191133 recorded processed.mkv with
        # hevc_nvenc at cq 19 and still carried `"lossless": true`, which any
        # downstream tool reading the manifest would have taken at face value.
        # Renamed, and the real per-output bit-exactness now lives under each
        # entry of "outputs" (st["lossless"]), computed from the encoder actually
        # used plus the depth and pixel format actually written.
        "no_frames_dropped": refused == 0
        and all(st.get("dropped", 0) == 0 for st in stats.values()),
        # True only if EVERY output is bit-exact. raw.mkv is pinned to ffv1 so
        # this is normally true, but processed.mkv is lossy whenever the operator
        # picks nvenc/x264, and the manifest says so rather than implying
        # otherwise.
        "lossless": all(bool(st.get("lossless")) for st in stats.values()) if stats else False,
    }
    for name, st in stats.items():
        key = "raw_settings" if name == "raw" else "settings"
        manifest.setdefault("requested", {})[name] = (meta or {}).get(key)
    if (meta or {}).get("encoder_fallback"):
        # The operator asked for an encoder this ffmpeg lacks; say so here, not
        # only in the console, since `requested` above already holds the swap.
        manifest["encoder_fallback"] = meta["encoder_fallback"]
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
    Offered blind, a preset list is a guess , NVENC may not exist at all.

    On a worker thread: finding ffmpeg launches every ffmpeg.exe on PATH, which
    took 5-15 s here. Run on the event loop, it froze the whole server on every
    page load: the state websocket (device chips, frame size) waited behind it."""
    return await asyncio.to_thread(_encoder_info)


def _encoder_info() -> dict:
    import shutil as _sh
    # `ffmpeg: bool(which("ffmpeg"))` claimed the encoder was available while every
    # launch failed with STATUS_DLL_NOT_FOUND, so the UI offered NVENC presets that
    # silently produced no video. Report the binary we actually validated instead,
    # and fail loudly when nothing on PATH can start. Validated once per PATH (the
    # cache in ffmpeg_exe); a failed search is retried on the next page load.
    exe = ffmpeg_exe() or ffmpeg_exe(refresh=True)
    return {"encoders": ENCODERS, "presets": NVENC_PRESETS, "tunes": NVENC_TUNES,
            "rate_controls": RATE_CONTROLS, "multipass": MULTIPASS,
            "bit_depths": BIT_DEPTHS,
            "defaults": default_encoder_settings(),
            "default_output_dir": str(RECORDINGS_DIR),
            "ffmpeg": exe is not None,
            "ffmpeg_path": exe,
            "ffmpeg_on_path": bool(_sh.which("ffmpeg")),
            "ffmpeg_error": (None if exe else
                             "no ffmpeg on PATH could be executed; recordings would "
                             "produce no video"),
            "nvenc_available": ("hevc_nvenc" in _nvenc_probe() and
                                _encoder_runs(default_encoder_settings())[0])}


def _nvenc_probe() -> list:
    """Which nvenc encoders this machine can actually run.

    The old code started nvenc, waited 0.6s, and silently fell back to x264 if
    the process had died , so a recording could be many times larger than asked
    for with nothing on screen saying so. This reports the truth up front.
    """
    import subprocess as _sp, re as _re
    exe = ffmpeg_exe()
    if not exe:
        return []
    # One probe per binary: a recording start asks this every time (a characterization run
    # does it a thousand times), and the answer cannot change under a running
    # server unless the binary itself does.
    if exe in _NVENC_CACHE:
        return _NVENC_CACHE[exe]
    try:
        r = _sp.run([exe, "-hide_banner", "-encoders"], capture_output=True,
                    text=True, timeout=15)
        if r.returncode != 0:
            return []
        out = r.stdout
    except Exception:
        return []
    listed = _re.findall(r"^\s*\S+\s+(\S+_nvenc)\b", out, _re.MULTILINE)
    # Listed is not runnable. A build compiled with NVENC still lists it on a
    # machine with no NVIDIA GPU or driver, and then dies at launch. So each
    # encoder the UI can choose gets a one-frame test encode; only those that
    # actually run are reported.
    found = []
    for enc in listed:
        if enc not in ENCODERS:
            continue
        try:
            r = _sp.run([exe, "-hide_banner", "-loglevel", "error",
                         "-f", "lavfi", "-i", "color=c=gray:s=256x256:d=0.1",
                         "-frames:v", "1", "-c:v", enc, "-f", "null", "-"],
                        capture_output=True, timeout=20)
            if r.returncode == 0:
                found.append(enc)
        except Exception:
            pass
    _NVENC_CACHE[exe] = found
    return found


_NVENC_CACHE: dict = {}
_FALLBACK_WARNED: set = set()
_ENCODE_OK: dict = {}


def _encoder_runs(settings: dict) -> tuple:
    """(ok, reason): whether processed.mkv's exact command line runs here.

    Two frames through build_command() in the processed saver's own payload
    mode, so every option the recording will pass is exercised. Cached per
    binary and settings: a characterization run starts a thousand recordings with the same
    ones, and the answer cannot change under a running server.
    """
    import tempfile, subprocess as _sp
    key = (ffmpeg_exe(), tuple(sorted(settings.items())))
    if key in _ENCODE_OK:
        return _ENCODE_OK[key]
    w, h = 256, 256
    out_depth = 8   # the processed saver is fed 8-bit BGR
    try:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "probe.mkv"
            cmd = build_command(out, 30, w, h, False, out_depth, settings,
                                rec_mode="bgr24")
            r = _sp.run(cmd, input=bytes(w * h * 3) * 2, capture_output=True,
                        timeout=30)
            ok = r.returncode == 0 and out.exists() and out.stat().st_size > 0
            tail = r.stderr.decode(errors="replace").strip().splitlines()[-3:]
            why = "" if ok else ("; ".join(tail) or
                                 f"ffmpeg exited with code {r.returncode}")
    except Exception as e:
        ok, why = False, str(e)
    _ENCODE_OK[key] = (ok, why)
    return ok, why


def _warn_fallback(fb: dict) -> None:
    # Once per encoder, not per session: a characterization run starts a thousand.
    if fb["requested"] in _FALLBACK_WARNED:
        return
    _FALLBACK_WARNED.add(fb["requested"])
    log_event("RECORD", f"{fb['requested']} cannot run with these settings in this "
                        f"ffmpeg ({fb.get('reason') or 'unknown error'}); "
                        f"processed.mkv uses libx264 instead", level="WARN")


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


# ── One-Offs ────────────────────────────────────────────────────
# Hard-coded programs too involved for a JSON script. Each one's logic lives in
# app/oneoffs/; this section only wires it to the pumps, trackers and recorder.
from .oneoffs import lhs_spontaneous as lhs

_lhs_runner = lhs.LhsRunner()


def _pick_path(kind: str, initial: str = "") -> str:
    """Open a native folder/file dialog ON THE SERVER and return the choice.

    The files are written by the server, so the path has to be one the server
    can open; a browser picker only ever hands back a sandboxed handle. The lab
    PC runs both, so the dialog appears in front of the operator. Runs in a
    worker thread with its own throwaway Tk root, which is the only safe way to
    use tkinter from a non-main thread.
    """
    import tkinter
    from tkinter import filedialog
    root = tkinter.Tk()
    try:
        root.withdraw()
        root.attributes("-topmost", True)
        if kind == "dir":
            start = initial if initial and Path(initial).is_dir() else None
            return filedialog.askdirectory(parent=root, title="Select output folder",
                                           initialdir=start, mustexist=False) or ""
        start = initial if initial and Path(initial).is_dir() else None
        if kind == "video":
            return filedialog.askopenfilename(
                parent=root, title="Load recording", initialdir=start,
                filetypes=[("Video", " ".join(f"*{e}" for e in sorted(VIDEO_EXTS))),
                           ("All files", "*.*")]) or ""
        if kind == "save":
            return filedialog.asksaveasfilename(
                parent=root, title="Save config", initialdir=start,
                defaultextension=".json", filetypes=[("JSON", "*.json")]) or ""
        return filedialog.askopenfilename(
            parent=root, title="Load config", initialdir=start,
            filetypes=[("Config", "*.json"), ("All files", "*.*")]) or ""
    finally:
        root.destroy()


async def _pick(kind: str, initial: str = "") -> dict:
    try:
        import tkinter  # noqa: F401
    except ImportError:
        raise HTTPException(501, "No native dialog on this server; type the path instead")
    try:
        path = await asyncio.to_thread(_pick_path, kind, initial)
    except Exception as exc:   # e.g. no display on a headless box
        raise HTTPException(501, f"Native dialog unavailable ({exc}); type the path instead")
    return {"path": path}


@app.post("/api/oneoffs/pick-dir")
@app.post("/api/pick-dir")
async def pick_dir(data: dict | None = None):
    """Native folder dialog on the server, opened at `start` when it exists.
    Shared by the Recording pane and the One-Offs."""
    return await _pick("dir", str((data or {}).get("start") or "").strip())


@app.post("/api/oneoffs/pick-file")
async def oneoffs_pick_file(data: dict | None = None):
    """Native open dialog, opened at `start` when it exists."""
    return await _pick("file", str((data or {}).get("start") or "").strip())


@app.post("/api/pick-video")
async def pick_video(data: dict | None = None):
    """Native open dialog for a recording to play back, from anywhere. Opens in
    `start` when it exists, else the recordings folder."""
    start = str((data or {}).get("start") or "").strip()
    if not start or not Path(start).is_dir():
        start = str(RECORDINGS_DIR)
    return await _pick("video", start)


@app.post("/api/oneoffs/pick-save")
async def oneoffs_pick_save(data: dict | None = None):
    """Native save dialog (the operator types the name), opened at `start`."""
    return await _pick("save", str((data or {}).get("start") or "").strip())


# ── On-Demand Deposition (manual) ───────────────────────────────
from .oneoffs import deposition as depo

_current_script: str | None = None   # the script a button or the loop started


async def _run_named_script(name: str) -> None:
    """Run a saved script and wait for it to end. The loop's way of calling
    what POST /api/scripts/{name}/run starts and forgets."""
    global _current_script
    if not _script_engine:
        raise depo.DepositionError("Script engine not initialized")
    try:
        commands = await asyncio.to_thread(load_script, SCRIPTS_DIR, name)
    except FileNotFoundError:
        raise depo.DepositionError(f"Script '{name}' not found")
    _current_script = name
    try:
        await _script_engine.run(commands)
    except ScriptError as exc:
        raise depo.DepositionError(f"Script '{name}': {exc}")
    finally:
        _current_script = None


def _tracker_live(name: str) -> dict | None:
    tracker = _tracker_engine.get_tracker(name) if name else None
    return None if tracker is None else tracker.live_state()


def _depo_log(message: str) -> None:
    log_event("DEPOSITION", message)


def _deposition_snapshot() -> dict:
    """Where the stage is, what each pump is set to, and the recording folder
    (None unless recording), taken at the moment a droplet is deposited."""
    with state_lock:
        pos = {}
        for axis in "xyz":
            actual = getattr(state, f"stage_{axis}")
            pos[axis] = actual if actual is not None else getattr(state, f"stage_desired_{axis}")
        return {"position": pos, "pressures": [round(float(p), 3) for p in state.pump_setpoints],
                "record_dir": str(_record_session) if (state.recording and _record_session) else None}


_deposition = depo.DepositionRunner(
    _run_named_script, _tracker_live,
    stop_script=lambda: _script_engine.stop() if _script_engine else None,
    log=_depo_log, snapshot=_deposition_snapshot)
bus.on("command", _deposition.on_command)


@app.post("/api/oneoffs/deposition/start")
async def deposition_start(data: dict):
    if _script_engine and _script_engine.running:
        raise HTTPException(409, "A script is running; stop it first")
    try:
        _deposition.start(data)
    except depo.DepositionError as exc:
        raise HTTPException(400, str(exc))
    _depo_log("Started")
    return {"ok": True}


@app.post("/api/oneoffs/deposition/stop")
async def deposition_stop():
    await _deposition.stop()
    return {"ok": True}


@app.get("/api/oneoffs/deposition/status")
async def deposition_status():
    return {**_deposition.status(),
            "script": _current_script,
            "script_running": bool(_script_engine and _script_engine.running)}


@app.post("/api/oneoffs/deposition/save")
async def deposition_save(data: dict):
    try:
        return await asyncio.to_thread(depo.save_config, str(data.get("path") or ""),
                                       data.get("config"))
    except (depo.DepositionError, OSError) as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/oneoffs/deposition/load")
async def deposition_load(data: dict):
    try:
        cfg = await asyncio.to_thread(depo.load_config, str(data.get("path") or ""))
    except depo.DepositionError as exc:
        raise HTTPException(400, str(exc))
    scripts = {s["name"] for s in await asyncio.to_thread(list_scripts, SCRIPTS_DIR)}
    cfg, notes = depo.drop_missing(cfg, scripts, set(_tracker_engine.trackers))
    return {"config": cfg, "notes": notes}


# ── Array-wise (hybrid) ─────────────────────────────────────────
# The logic is app/oneoffs/gridarray.py; this section wires it to the script
# engine, the stage, the pumps and the clip recorder.
from .oneoffs import gridarray as grid
from . import cliprec

STAGE_UM_PER_STEP_DEFAULT = 0.62


def _um_per_step() -> float:
    """Microns per stage step: one value for all axes, kept in config.json.
    ponytail: per-axis values if the axes ever differ, same key as a dict."""
    try:
        v = float((_load_config().get("stage_calibration") or {}).get("um_per_step"))
    except (TypeError, ValueError):
        return STAGE_UM_PER_STEP_DEFAULT
    return v if math.isfinite(v) and v > 0 else STAGE_UM_PER_STEP_DEFAULT


set_um_per_step(_um_per_step())   # scripts' "unit": "um" moves use it


def _grid_log(message: str) -> None:
    log_event("GRID", message)


async def _grid_run_script(body: list, on_step) -> None:
    global _current_script
    if not _script_engine:
        raise grid.GridError("Script engine not initialized")
    _script_engine.on_step = on_step
    _current_script = "array-wise"
    try:
        await _script_engine.run(body)
    except ScriptError as exc:
        raise grid.GridError(f"Script: {exc}")
    finally:
        _script_engine.on_step = None
        _current_script = None


def _grid_position() -> dict:
    """Reported position; the commanded one when there is no stage."""
    if _stage is not None:
        x, y, z = _stage.get_position()
        return {"x": x, "y": y, "z": z}
    with state_lock:
        return {a: float(getattr(state, f"stage_desired_{a}")) for a in "xyz"}


def _grid_tracker_problem(name: str) -> str | None:
    tracker = _tracker_engine.get_tracker(name)
    if tracker is None:
        return f"Tracker '{name}' does not exist"
    return None if tracker.enabled else f"Tracker '{name}' is switched off"


def _grid_stage_stop() -> None:
    if _stage is not None:
        try:
            _stage.jog_stop("all")
        except Exception as exc:
            _grid_log(f"Stage stop failed: {exc}")


_grid_store = grid.GridStore(log=_grid_log)
_grid = grid.GridRunner(_grid_store, grid.GridHooks(
    run_script=_grid_run_script,
    stop_script=lambda: _script_engine.stop() if _script_engine else None,
    command=lambda cmd: execute_hardware_command(cmd, _pump, _stage),
    position=_grid_position,
    has_stage=lambda: _stage is not None,
    stage_settings=lambda: {a: dict(s) for a, s in state.stage_settings.items()},
    pump_setpoints=lambda: list(state.pump_setpoints),
    stage_stop=_grid_stage_stop,
    recording_folder=lambda: str(_record_session) if (state.recording and _record_session) else None,
    clips=lambda run_dir, record: _grid_clips(run_dir, record),
    tracker_problem=lambda name: _grid_tracker_problem(name),
    mark_trigger=lambda t_s: _script_engine.mark_trigger(t_s) if _script_engine else None,
    sleep=sleep_exact, log=_grid_log))
bus.on("command", _grid.on_command)


def _hardware_logger():
    """Where the poller's pump and stage rows go: the recording's data logger,
    else the open Array-wise clip's."""
    if _datalogger is not None:
        return _datalogger
    clip = state.rec_clip
    return clip.logger if clip is not None else None


def _grid_build_clip(folder: Path, request: dict) -> "cliprec.Clip":
    """One armed clip: raw.mkv's encoder running and idle, and the data files
    open. It launches ffmpeg, so it runs on a worker thread, never the loop.
    The saver is set up as _start_recording sets up raw.mkv."""
    import shutil
    frame = get_latest_frame()
    if frame is None:
        raise cliprec.ClipError("No camera frame: split recording needs a video source")
    h, w = frame.shape[:2]
    fps = max(1, int(request.get("fps") or state.fps_nominal or state.fps or 30))
    is16 = state.camera_bit_depth == 12 and get_raw16_frame() is not None
    src_fps = float(getattr(state, "fps_measured", 0) or 0) or float(
        getattr(state, "fps_nominal", 0) or 0)
    settings = _validate(request.get("encoder_settings") or {})
    settings.update({"encoder": "ffv1", "bit_depth": "source"})
    raw_codec = request.get("raw_codec") or "ffv1"
    if raw_codec not in RAW_CODECS:
        raise cliprec.ClipError(f"raw_codec must be one of {RAW_CODECS}")
    folder.mkdir(parents=True)
    saver = VideoSaver("raw")
    saver.rec_mode = "gray16" if is16 else "gray8"
    saver.set_fps(fps, src_fps)
    if not saver.start(folder / "raw.mkv", fps=fps, width=w, height=h, is_16bit=is16,
                       settings=settings, spool_dir=folder / ".spool_raw",
                       limit_bytes=int(request.get("spool_limit_bytes") or 0),
                       spool_backend="ram", raw_codec=raw_codec):
        err = saver.error
        shutil.rmtree(folder, ignore_errors=True)
        raise cliprec.ClipError(err or "The raw encoder failed to start")
    logger = DataLogger(str(folder / "data.csv"), _stage, _filter_pipeline, _tracker_engine,
                        state, state_lock)
    optics = _optics()
    meta = {"run": folder.parent.name, "fps": fps, "size": [w, h],
            "bit_depth": 12 if is16 else 8, "raw_codec": raw_codec,
            "magnification": optics["magnification"], "um_per_px": optics["current_um_per_px"],
            "trackers": _tracker_engine.as_dict()}
    return cliprec.Clip(folder, saver, logger, _raw_frame_for_saver, meta)


def _grid_clips(run_dir: Path, record: dict):
    """A clip recorder for one run. Split recording and a normal recording are
    kept apart: one or the other."""
    if state.recording or state.record_draining:
        raise grid.GridError("A recording is running: stop it, or untick Split recording")
    return cliprec.ClipSession(run_dir, lambda folder: _grid_build_clip(folder, record))


def _grid_fail(exc: Exception) -> HTTPException:
    """BUSY and NEEDS_CONFIRM are 409 (the UI retries the second with confirm
    set); everything else is the operator's input."""
    msg = str(exc)
    return HTTPException(409 if msg.startswith(("BUSY", "NEEDS_CONFIRM")) else 400, msg)


def _grid_payload() -> Response:
    """The data as last saved, spliced in as text: re-encoding a big
    grid_data.json here took ~7 ms of event loop per fetch, mid-cell."""
    rest = json.dumps({**_grid.status(), "um_per_step": _um_per_step(),
                       "workspace": grid.workspace_polygon(_grid_store.data["workspace"]["corners"])})
    return Response('{"data": ' + _grid_store.text + ", " + rest[1:], media_type="application/json")


async def _grid_script(name, optional: bool = False) -> list:
    name = str(name or "").strip()
    if not name and optional:
        return []
    if not name:
        raise HTTPException(400, "Choose a script first")
    try:
        return await asyncio.to_thread(load_script, SCRIPTS_DIR, name)
    except FileNotFoundError:
        raise HTTPException(404, f"Script '{name}' not found")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _grid_can_start(data: dict | None = None) -> None:
    if _script_engine and _script_engine.running:
        raise HTTPException(409, "A script is running; stop it first")
    if (data or {}).get("split"):
        if state.recording or state.record_draining:
            raise HTTPException(409, "A recording is running: stop it, or untick Split recording")
        if get_latest_frame() is None:
            raise HTTPException(409, "No camera frame: split recording needs a video source")



@app.get("/api/hardware/poll")
async def get_hardware_poll():
    p = _hardware_poller
    return {"hz": p.target_hz if p else _poll_hz(_load_config()),
            "measured_hz": round(p.measured_hz, 1) if p else 0.0,
            "min": HardwarePoller.MIN_HZ, "max": HardwarePoller.MAX_HZ}


@app.post("/api/hardware/poll")
async def set_hardware_poll(data: dict):
    """How often pumps and stage are read into data_hardware.csv. Applied at
    once and kept in config.json."""
    try:
        hz = float(data.get("hz"))
    except (TypeError, ValueError):
        raise HTTPException(400, "Hz must be a number")
    if not (math.isfinite(hz) and HardwarePoller.MIN_HZ <= hz <= HardwarePoller.MAX_HZ):
        raise HTTPException(400, f"Hz must be {HardwarePoller.MIN_HZ:g} to {HardwarePoller.MAX_HZ:g}")
    if _hardware_poller is not None:
        _hardware_poller.set_rate(hz)

    def write():
        cfg = _load_config()
        cfg["hardware_poll_hz"] = hz
        _save_config(cfg)
    await asyncio.to_thread(write)
    return await get_hardware_poll()


@app.get("/api/stage/calibration")
async def get_stage_calibration():
    return {"um_per_step": await asyncio.to_thread(_um_per_step)}


@app.post("/api/stage/calibration")
async def set_stage_calibration(data: dict):
    try:
        v = float(data.get("um_per_step"))
    except (TypeError, ValueError):
        raise HTTPException(400, "µm/step must be a number")
    if not (math.isfinite(v) and v > 0):
        raise HTTPException(400, "µm/step must be greater than 0")
    # A grid's cell positions are computed from it, so it cannot change mid-run.
    if _grid.busy:
        raise HTTPException(409, "An Array-wise job is running; stop it first")

    def write():
        cfg = _load_config()
        cfg["stage_calibration"] = {"um_per_step": v}
        _save_config(cfg)
    await asyncio.to_thread(write)
    set_um_per_step(v)
    return {"um_per_step": v}


@app.get("/api/oneoffs/grid/status")
async def grid_status():
    return {**_grid.status(), "position": _grid_position(), "has_stage": _stage is not None,
            "script_running": bool(_script_engine and _script_engine.running)}


@app.get("/api/oneoffs/grid/data")
async def grid_data():
    return _grid_payload()


@app.post("/api/oneoffs/grid/load")
async def grid_load(data: dict):
    if _grid.busy:
        raise HTTPException(409, "An Array-wise job is running; stop it first")
    folder = str(data.get("folder") or "").strip()
    try:
        # Blank is the default recordings folder, as it is for Record.
        await asyncio.to_thread(_grid_store.load, folder or str(RECORDINGS_DIR))
    except grid.GridError as exc:
        raise _grid_fail(exc)
    await _grid.end_manual_session()
    return _grid_payload()


@app.post("/api/oneoffs/grid/define")
async def grid_define(data: dict):
    """Set the grid. `origin: "here"` takes the stage's position now; `center`
    puts the array in the middle of the workspace, at the stage's Y now."""
    if _grid.busy:
        raise HTTPException(409, "An Array-wise job is running; stop it first")
    raw = dict(data.get("grid") or {})
    raw["um_per_step"] = await asyncio.to_thread(_um_per_step)
    if data.get("origin") == "here":
        raw["origin_steps"] = _grid_position()
    elif _grid_store.grid is not None and "origin_steps" not in raw:
        raw["origin_steps"] = _grid_store.grid["origin_steps"]
    center_y = _grid_position()["y"] if data.get("center") and data.get("origin") != "here" else None
    try:
        await asyncio.to_thread(_grid_store.define, raw, bool(data.get("confirm")), center_y)
    except grid.GridError as exc:
        raise _grid_fail(exc)
    return _grid_payload()


@app.post("/api/oneoffs/grid/reset")
async def grid_reset():
    """No grid, no origin. A grid_data.json with runs or markers is archived."""
    if _grid.busy:
        raise HTTPException(409, "An Array-wise job is running; stop it first")
    await _grid.end_manual_session()
    try:
        await asyncio.to_thread(_grid_store.reset)
    except grid.GridError as exc:
        raise _grid_fail(exc)
    return _grid_payload()


@app.post("/api/oneoffs/grid/arrays")
async def grid_arrays(data: dict):
    """Lay out `layout.count` arrays of the grid in the workspace, at the Y the
    stage is at now; the gaps are the ones typed at the workspace's edges."""
    if _grid.busy:
        raise HTTPException(409, "An Array-wise job is running; stop it first")
    gaps = list(data.get("gaps") or [None, None])[:2]
    raw = {**(data.get("grid") or {}), "um_per_step": await asyncio.to_thread(_um_per_step)}
    try:
        gaps = [None if v in (None, "") else grid._num({"gap": v}, "gap", 0) for v in gaps + [None] * 2][:2]
        await asyncio.to_thread(_grid_store.make_arrays, raw, data.get("layout"), data.get("markers"),
                                _grid_position()["y"], tuple(gaps), bool(data.get("confirm")))
    except grid.GridError as exc:
        raise _grid_fail(exc)
    return _grid_payload()


@app.post("/api/oneoffs/grid/array")
async def grid_array(data: dict):
    """Make another of the laid-out arrays the one everything works on."""
    if _grid.busy:
        raise HTTPException(409, "An Array-wise job is running; stop it first")
    try:
        await asyncio.to_thread(_grid_store.select_array, data.get("index"))
    except grid.GridError as exc:
        raise _grid_fail(exc)
    await _grid.end_manual_session()
    return _grid_payload()


@app.post("/api/oneoffs/grid/dumps")
async def grid_dumps(data: dict):
    """Where an automatic run would start and end, for the preview. Moves nothing.
    The cells place them, so no script is needed."""
    body = await _grid_script(data.get("script"), True)
    try:
        return _grid.plan_dumps(data, body)
    except grid.GridError as exc:
        raise _grid_fail(exc)


@app.post("/api/oneoffs/grid/dump")
async def grid_dump(data: dict):
    """Go to the start (or end) point of the run the request describes."""
    body = await _grid_script(data.get("script"), True)
    try:
        _grid.start_move_dump(data, body, str(data.get("which") or ""))
    except grid.GridError as exc:
        raise _grid_fail(exc)
    return {"ok": True}


@app.post("/api/oneoffs/grid/workspace")
async def grid_workspace(data: dict):
    """Mark a corner of the usable area where the stage is now; {"clear": true}
    forgets them all."""
    if _grid.busy:
        raise HTTPException(409, "An Array-wise job is running; stop it first")
    corner = None if data.get("clear") else str(data.get("corner") or "")
    try:
        await asyncio.to_thread(_grid_store.set_workspace, corner, _grid_position())
    except grid.GridError as exc:
        raise _grid_fail(exc)
    return _grid_payload()


@app.post("/api/oneoffs/grid/move")
async def grid_move(data: dict):
    try:
        _grid.start_move(str(data.get("cell") or ""), data.get("y_um"))
    except grid.GridError as exc:
        raise _grid_fail(exc)
    return {"ok": True}


@app.post("/api/oneoffs/grid/run")
async def grid_run(data: dict):
    _grid_can_start(data)
    name = str(data.get("script") or "").strip()
    body = await _grid_script(name)
    try:
        _grid.start_manual(str(data.get("cell") or ""), name, body, split=bool(data.get("split")),
                           record=data.get("record") or {},
                           confirm_rerun=bool(data.get("confirm_rerun")),
                           save=data.get("save") is not False)
    except grid.GridError as exc:
        raise _grid_fail(exc)
    _grid_log(f"Manual: {name} in {data.get('cell')}")
    return {"ok": True}


@app.post("/api/oneoffs/grid/plan")
async def grid_plan(data: dict):
    body = await _grid_script(data.get("script"), data.get("design") == "trigger")
    try:
        return _grid.plan(data, body)
    except grid.GridError as exc:
        raise _grid_fail(exc)


@app.post("/api/oneoffs/grid/lhs")
async def grid_lhs(data: dict):
    """The Latin hypercube Start would run over this selection (seed included)."""
    body = await _grid_script(data.get("script"))
    try:
        return _grid.lhs(data, body)
    except grid.GridError as exc:
        raise _grid_fail(exc)


@app.post("/api/oneoffs/grid/auto/start")
async def grid_auto_start(data: dict):
    _grid_can_start(data)
    body = await _grid_script(data.get("script"), data.get("design") == "trigger")
    try:
        run_id = _grid.start_auto(data, body)
    except grid.GridError as exc:
        raise _grid_fail(exc)
    _grid_log(f"Automatic: {data.get('script') or 'trigger only'} over {len(data.get('cells') or [])} cells ({run_id})")
    return {"ok": True, "run": run_id}


@app.post("/api/oneoffs/grid/markers/start")
async def grid_markers_start(data: dict):
    _grid_can_start()
    try:
        _grid.start_markers(data)
    except grid.GridError as exc:
        raise _grid_fail(exc)
    _grid_log("Markers: started")
    return {"ok": True}


@app.post("/api/oneoffs/grid/text/plan")
async def grid_text_plan(data: dict):
    """The strokes Spray text would draw, for the preview. Moves nothing."""
    try:
        return _grid.plan_text(data, await asyncio.to_thread(_um_per_step))
    except grid.GridError as exc:
        raise _grid_fail(exc)


@app.post("/api/oneoffs/grid/text/start")
async def grid_text_start(data: dict):
    _grid_can_start()
    try:
        _grid.start_text(data, await asyncio.to_thread(_um_per_step))
    except grid.GridError as exc:
        raise _grid_fail(exc)
    _grid_log(f"Text: {data.get('text')!r} started")
    return {"ok": True}


@app.post("/api/oneoffs/grid/image/plan")
async def grid_image_plan(data: dict):
    """Where Spray image would put each spot, and its time. Moves nothing."""
    try:
        return _grid.plan_image(data, await asyncio.to_thread(_um_per_step))
    except grid.GridError as exc:
        raise _grid_fail(exc)


@app.post("/api/oneoffs/grid/image/start")
async def grid_image_start(data: dict):
    _grid_can_start()
    try:
        _grid.start_image(data, await asyncio.to_thread(_um_per_step))
    except grid.GridError as exc:
        raise _grid_fail(exc)
    _grid_log("Image: resumed" if data.get("resume") else f"Image: {data.get('name')!r} started")
    return {"ok": True}


@app.post("/api/oneoffs/grid/stop")
async def grid_stop():
    await _grid.stop()
    return {"ok": True}


@app.post("/api/oneoffs/lhs/generate")
async def lhs_generate(data: dict):
    try:
        # CVT is a few seconds of k-means; keep it off the event loop.
        return await asyncio.to_thread(lhs.generate, data.get("rows"), data.get("n", 1000),
                                       data.get("seed"), data.get("design") or "cvt",
                                       data.get("boundary", True) is not False)
    except lhs.LhsError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/oneoffs/lhs/load")
async def lhs_load(data: dict):
    try:
        root, cfg = lhs.load_config(str(data.get("path") or "").strip())
    except lhs.LhsError as exc:
        raise HTTPException(400, str(exc))
    # Trackers only live for a server session, so after a restart the run's
    # tracker is gone. config.json holds its full settings: put it back, so a
    # resume measures with the same tracker it started with.
    t = cfg.get("tracker") or {}
    if t.get("name") and isinstance(t.get("settings"), dict):
        with _tracker_engine._lock:
            if _tracker_engine.get_tracker(t["name"]) is None:
                try:
                    restored = ChannelTracker.from_dict({**t["settings"], "name": t["name"]})
                    _tracker_engine.add_tracker(restored)
                    cfg["tracker_restored"] = True
                    log_event("ONEOFFS", f"Restored tracker {t['name']!r} from {root / lhs.CONFIG_NAME}")
                except Exception as exc:
                    log_event("ONEOFFS", f"Could not restore tracker {t['name']!r}: {exc}",
                              level="WARN")
    return cfg


def _lhs_hooks(cfg: dict) -> "lhs.RunnerHooks":
    water = int(cfg["pumps"]["water_channel"])
    oil = int(cfg["pumps"]["oil_channel"])
    # A run may have no tracker: it then only records, and its results.json
    # carries the pressures, the objective and null measurements.
    name = (cfg.get("tracker") or {}).get("name") or None
    request = dict(cfg["record"].get("request") or {})
    request["fps"] = cfg["record"]["fps"]

    def set_pressures(pw: float, po: float) -> None:
        execute_hardware_command({"set_pressure": {"channel": water + 1, "pressure": pw}},
                                 _pump, _stage)
        execute_hardware_command({"set_pressure": {"channel": oil + 1, "pressure": po}},
                                 _pump, _stage)

    def read_pressures() -> tuple:
        if _pump is None:
            return (None, None)
        return (_pump.get_pressure(water), _pump.get_pressure(oil))

    # The tracker thread appends to the run accumulators while these run, so
    # both go through the engine lock the tracker thread itself holds.
    def reset_tracker() -> bool:
        if name is None:
            return True
        with _tracker_engine._lock:
            tracker = _tracker_engine.get_tracker(name)
            if tracker is None:
                return False
            tracker.reset_state()
            return True

    def tracker_stats(duration_s: float):
        if name is None:
            optics = _optics()
            return {"magnification": optics["magnification"],
                    "um_per_px": optics["current_um_per_px"]}
        with _tracker_engine._lock:
            tracker = _tracker_engine.get_tracker(name)
            if tracker is None:
                return None
            stats = tracker.run_stats(duration_s)
            stats["magnification"] = _optics()["magnification"]
            return stats

    async def start_recording(folder: Path) -> dict:
        return await _start_recording(dict(request), folder)

    async def stop_recording() -> dict:
        return await record_stop()

    def log(msg: str, level: str = "INFO") -> None:
        log_event("ONEOFFS", msg, level=level)

    return lhs.RunnerHooks(set_pressures, read_pressures, reset_tracker, tracker_stats,
                           start_recording, stop_recording, log)


def _lhs_write_config(data: dict, *, session: bool) -> tuple[Path, dict]:
    """Validate a Spontaneous Characterization request and write its config.json.

    Shared by Record (which then runs it) and Save config (which only writes
    it). A folder that already holds a config.json is updated in place, keeping
    every point's done flag, but only if the request describes the same
    corridor and the same points: anything else would mix two experiments in
    one folder, so it is refused.
    """
    root_s = str(data.get("root") or "").strip()
    if not root_s:
        raise HTTPException(400, "Select an output directory first")
    root = Path(root_s).expanduser()
    points = data.get("points") or []
    if not points:
        raise HTTPException(400, "Generate the sample points first")
    name = str(data.get("tracker") or "")
    tracker = _tracker_engine.get_tracker(name) if name else None
    # The tracker is optional: with none, the run records without measuring.
    if name and (tracker is None or tracker.type != "array"):
        raise HTTPException(400, "Select an array tracker")
    try:
        duration = float(data.get("duration_s"))
        settle = float(data.get("settle_s", 0))
        fps = max(1, int(data.get("fps") or 30))
        water, oil = int(data.get("water_channel", 0)), int(data.get("oil_channel", 1))
    except (TypeError, ValueError):
        raise HTTPException(400, "Record time, settle time, FPS and channels must be numbers")
    if duration <= 0 or settle < 0:
        raise HTTPException(400, "Record time must be > 0 and settle time >= 0")
    if water == oil or min(water, oil) < 0:
        raise HTTPException(400, "Water and oil must be two different pump channels")
    record = {"duration_s": duration, "settle_s": settle, "fps": fps,
              "request": {k: data.get("record_request", {}).get(k)
                          for k in ("bit_depth", "save_raw", "draw_roi", "encoder_settings",
                                    "overlay_scale")
                          if k in (data.get("record_request") or {})}}
    tracker_info = {"name": name, "settings": tracker.as_dict()} if tracker else None
    try:
        root.mkdir(parents=True, exist_ok=True)
        if (root / lhs.CONFIG_NAME).is_file():
            _, cfg = lhs.load_config(root)
            if not lhs.same_plan(cfg, data.get("rows"), points):
                raise HTTPException(409, "That folder already holds a different characterization run; "
                                         "load its config or choose another folder")
        else:
            design = data.get("design") if data.get("design") in lhs.DESIGNS else "lhs"
            boundary = bool(data.get("boundary")) and design == "cvt"
            rows_ok = lhs.validate_rows(data.get("rows"))
            # The vertices are recorded first. A request that says it carries
            # them must carry exactly the corridor's 8, in order: anything else
            # would label some other setpoints "vertex".
            try:
                n_vertices = int(data.get("n_vertices") or 0)
            except (TypeError, ValueError):
                raise HTTPException(400, "n_vertices must be an integer")
            if n_vertices:
                want = lhs.vertex_points(rows_ok)
                got = [[round(float(p[0]), 2), round(float(p[1]), 2)] for p in points[:n_vertices]]
                if got != want:
                    raise HTTPException(400, "The first points must be the corridor's 8 vertices; "
                                             "Generate again")
            try:
                n_sampled = int(data.get("n") or (len(points) - n_vertices))
            except (TypeError, ValueError):
                n_sampled = len(points) - n_vertices
            gen = {"rows": rows_ok, "n_vertices": n_vertices,
                   "n": n_sampled, "seed": data.get("seed"), "design": design,
                   "boundary": boundary,
                   "method": (lhs.CVT_BOUNDARY_METHOD if boundary else lhs.CVT_METHOD)
                             if design == "cvt" else lhs.METHOD,
                   "nn_min_mbar": data.get("nn_min_mbar"),
                   "nn_mean_mbar": data.get("nn_mean_mbar"),
                   "gap_max_mbar": data.get("gap_max_mbar"),
                   "points": [[round(float(p[0]), 2), round(float(p[1]), 2)] for p in points]}
            gen["polygon"] = lhs.polygon(gen["rows"])
            cfg = lhs.new_config(root, gen, water_channel=water, oil_channel=oil,
                                 record=record, tracker=tracker_info or {})
        # A resume may change the record settings or the tracker; each session
        # is logged, and every results.json carries the duration it used.
        cfg["pumps"] = {"water_channel": water, "oil_channel": oil}
        cfg["record"] = record
        # No tracker selected clears the run's saved one, so a resume that
        # drops it really does record without it.
        cfg["tracker"] = tracker_info or {}
        if session:
            cfg.setdefault("sessions", []).append(
                {"started": time.strftime("%Y-%m-%dT%H:%M:%S"), "record": record,
                 "tracker": name, "pumps": cfg["pumps"],
                 "done_at_start": sum(1 for p in cfg["points"] if p.get("done"))})
        lhs.save_config(root, cfg)
    except lhs.LhsError as exc:
        raise HTTPException(400, str(exc))
    except OSError as exc:
        raise HTTPException(400, f"Cannot write to {root}: {exc}")
    return root, cfg


@app.post("/api/oneoffs/lhs/save")
async def lhs_save(data: dict):
    """Write the plan's config.json without recording anything. Load config
    reads it back later; Record into the same folder carries it on."""
    if _lhs_runner.running:
        raise HTTPException(409, "A characterization run is in progress")
    root, cfg = _lhs_write_config(data, session=False)
    log_event("ONEOFFS", f"Characterization config saved to {root / lhs.CONFIG_NAME}")
    return {"ok": True, "path": str(root / lhs.CONFIG_NAME), "config": cfg}


@app.post("/api/oneoffs/lhs/start")
async def lhs_start(data: dict):
    """Start a new run in `root`, or resume the one already saved there."""
    if _lhs_runner.running:
        raise HTTPException(409, "A characterization run is already in progress")
    if state.recording or state.record_draining:
        raise HTTPException(409, "A recording is already active; stop it first")
    if get_latest_frame() is None:
        raise HTTPException(503, "No camera frame available")
    root, cfg = _lhs_write_config(data, session=True)
    _lhs_runner.start(root, cfg, _lhs_hooks(cfg))
    log_event("ONEOFFS", f"Characterization run started in {root} "
                         f"({sum(1 for p in cfg['points'] if not p.get('done'))} points pending)")
    return {"ok": True, "config": cfg, "status": _lhs_runner.status()}


@app.post("/api/oneoffs/lhs/stop")
async def lhs_stop():
    await _lhs_runner.stop()
    return _lhs_runner.status()


@app.get("/api/oneoffs/lhs/status")
async def lhs_status():
    return _lhs_runner.status()


def _clahe_active() -> bool:
    f = _filter_pipeline.get("filter_clahe")
    return bool(f and f["enabled"])

@app.get("/api/screenshot")
async def screenshot():
    frame = get_latest_frame()
    if frame is None:
        raise HTTPException(503, "No camera frame available")
    # JPEG is an 8-bit format. cv2.imencode raises on a uint16 array, so at
    # 12-bit this endpoint used to return 500 , it only ever worked because the
    # capture path reduced every frame to 8 bits before it got here. Now that
    # the pipeline stays native, the reduction has to happen here, for the
    # display, exactly as it does in _encode_display_jpeg.
    if frame.dtype == np.uint16:
        frame = (frame >> 4).astype(np.uint8)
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
        wake = lambda: _offer(retained[0])      # noqa: E731  ends the wait below
        bus.on("display_tick", forward)
        bus.on("shutdown", wake)
        try:
            while not _stopping:                # Ctrl+C ends the stream
                try:
                    jpg = await asyncio.wait_for(q.get(), timeout=5.0)
                except asyncio.TimeoutError:
                    if _source_is_idle() and retained[0]:
                        # Paused video: keep the last good frame on screen. A
                        # heartbeat re-send keeps the still image alive in the
                        # browser and keeps the connection open.
                        jpg = retained[0]
                    else:
                        with state_lock:
                            live = state.source_type == "video"
                        # Running but starved: resend what we have rather than
                        # claiming the camera is gone. Otherwise the source is
                        # genuinely unavailable: show the placeholder.
                        #
                        # Never END the response here. This used to give up after
                        # 12 heartbeats (60 s without a camera), and the page
                        # never re-opens a finished stream: the last placeholder
                        # stayed frozen on screen while a video loaded later
                        # played underneath it (histogram and frame counter
                        # live, picture a dog). A client that leaves is noticed
                        # by Starlette, which cancels this generator.
                        jpg = (retained[0] or _make_placeholder()) if live else _make_placeholder()
                yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n")
        finally:
            bus.off("display_tick", forward)
            bus.off("shutdown", wake)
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
                    payload = state.to_json()      # strict JSON, see json_safe
                await ws.send_text(payload)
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
                sx, sy, sz = _stage.get_setpoints()
                state.stage_desired_x, state.stage_desired_y, state.stage_desired_z = sx, sy, sz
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
                # PHASE 1: this is frames REMAINING TO ENCODE, and the UI used to
                # label it "captured frames" -- the opposite quantity. It was also
                # `max()` over the two spool depths, which is not a total, and it
                # ignored the recorder FEEDS entirely, so frames queued in
                # Q_rec_raw/Q_rec_filt were invisible. That is why the number the
                # operator watched sat low while the raw feed was already
                # refusing frames.
                #
                # It still legitimately goes UP while draining: the producers have
                # stopped, but the recording thread is still moving frames out of
                # the feeds INTO the spools, so the total outstanding only falls
                # once the feeders overtake that. The UI now says "remaining" so
                # the rise reads correctly.
                spooled = sum(s.depth for s in (_raw_saver, _proc_saver)
                              if s is not None)
                feeds = rec_feed_stats()
                backlog = spooled + int(feeds.get("raw_backlog", 0) or 0) \
                    + int(feeds.get("filtered_backlog", 0) or 0)
                with state_lock:
                    state.record_backlog = backlog
                    state.record_captured = max(state.record_captured,
                                                _raw_saver.stats()["captured"]
                                                if _raw_saver is not None else 0)
                    done = 0 if state.recording else backlog
                    state.record_progress = float(done)
            _watchdog.heartbeat("camera")
            # P7D: report the tracker rate on this same tick. Its own counter
            # and its own window, so it can never be mistaken for the capture
            # rate sitting next to it in /api/state.
            _publish_tracker_rate()
            state.worker_ticks += 1
    except asyncio.CancelledError:
        raise


# ── P7J: the colour view ─────────────────────────────────────────────
# processed.mkv used to be an 8-bit GREY copy of the filter chain's output, with
# the ROI burned in as white dashes. That cannot show a tracker firing, and it
# cannot distinguish one tracker from another. The view is the operator-facing
# artefact, so it is now composed as BGR: the grey image, then the overlays drawn
# on top in colour.
#
# The colours deliberately match the live canvas in static/app.js, which draws
# red when idle and green when a gate flashes, PER GATE rather than per tracker
# -- a droplet crossing only the start gate must not light the end gate too.
# -- M1: overlay drawing moved to app/overlay.py --
# The compose worker PROCESS must draw the identical overlay without importing
# this module (Windows spawn re-imports everything; camera/pypylon must not be
# loaded twice). app/overlay.py is now the single source of truth for the
# drawing; it works from a plain-data SPEC built per frame by _overlay_spec().
# The in-process fallback and the worker call the same compose_bgr with the
# same spec, which is what makes their outputs byte-identical.
from . import overlay
for _ov_name in dir(overlay):
    if _ov_name.startswith("_OV_"):
        globals()[_ov_name] = getattr(overlay, _ov_name)


def _gate_spec(g):
    """One gate -> plain-data dict for the overlay spec, or None to skip."""
    if g is None:
        return None
    a, b = getattr(g, "point_a", None), getattr(g, "point_b", None)
    if not a or not b:
        return None
    return {"name": getattr(g, "name", None),
            "a": [a[0], a[1]], "b": [b[0], b[1]]}


def _tracker_spec(t):
    """One tracker -> plain-data dict for the overlay spec.

    The worker process cannot see tracker objects, so everything the drawer
    needs -- gates, quad, contours, flash state -- is copied into the spec each
    frame. Contours are the tracker's own order (largest-first); the cap
    truncates here so the drawer in either process stays bounded, and
    `contours_drawn` keeps its PHASE-2 semantics (truncated count when the cap
    binds, else the number of drawable contours).
    """
    spec = {"name": t.name,
            "enabled": getattr(t, "enabled", True),
            "type": t.type,
            "flash_at": getattr(t, "_last_edge_at", 0.0) or 0.0,
            "flash_gate": getattr(t, "_last_edge_gate", None)}
    if t.type == "array":
        spec["start_gate"] = _gate_spec(getattr(t, "start_gate", None))
        spec["end_gate"] = _gate_spec(getattr(t, "end_gate", None))
        quad = getattr(t, "_quad", None)
        spec["quad"] = ([[p[0], p[1]] for p in quad] if quad else None)
        cs = getattr(t, "_contours", None) or []
        kept = cs[:overlay._OV_MAX_CONTOURS]
        # FRESH lists, not references: the tracker thread rebuilds/mutates its
        # contours while this spec is being pickled on the proc thread; a
        # reference would let it change mid-serialization. ~40 tuples/frame.
        pts = [{"points": [(p[0], p[1]) for p in (c.get("points")
                                                  if isinstance(c, dict) else c)],
                "partial": bool(isinstance(c, dict) and c.get("partial"))}
               for c in kept]
        spec["contours"] = pts
        drawable = sum(1 for p in pts if p["points"] and len(p["points"]) >= 3)
        t.contours_drawn = len(kept) if len(cs) > len(kept) else drawable
    else:
        spec["gates"] = [_gate_spec(g)      # a square wave is nowhere on the frame
                         for g in (getattr(t, "gates", None) or []) if t.type != "square"]
    return spec


def _overlay_spec():
    """Everything _compose_processed_bgr will draw, as plain data."""
    trackers = []
    engine = _tracker_engine
    if engine is not None:
        trackers = [_tracker_spec(t) for t in engine.trackers.values()]
    roi = list(_histogram_roi) if _histogram_roi else None
    return {"roi": roi, "trackers": trackers, "scale": _overlay_scale}


# Frame pixels per CSS pixel of the operator's view, [x, y], reported by the
# browser at record start so processed.mkv's labels and lines come out the size
# they are on screen. None: overlay.py assumes a 1560 px wide view.
_overlay_scale = None


def _compose_processed_bgr(gray):
    """Grey image -> BGR canvas with the ROI and the trackers drawn on it.

    Thin delegate: the drawing itself lives in app/overlay.py so the compose
    worker process and this fallback share one implementation byte for byte.
    """
    return overlay.compose_bgr(gray, _overlay_spec())


# --M1BLOCKEND--
def _raw_frame_for_saver(raw, saver):
    """Payload for raw.mkv, from the CAPTURE feed. The frame is already
    pre-filter, so there is nothing to undo and no stash to consult.

    P7H: this used to be `_frame_to_record_gray(frame, _raw_saver)`, which read
    the single-slot `get_raw_frame()` / `get_raw16_frame()` stash. That was a
    pre-7C workaround from when one broadcast served both the filtered view and
    the recording; it was correct only because `ingest_frame` wrote the stash on
    the same thread that read it. Now the raw frame arrives on its own feed, so
    the stash is gone from the recording path entirely and the two are no longer
    coupled by thread affinity.
    """
    if raw.dtype == np.uint16:
        if getattr(saver, "rec_mode", "gray8") == "gray16":
            return as_gray(raw)          # the science copy keeps all 12 bits
        return (as_gray(raw) >> 4).astype(np.uint8)
    return as_gray(raw)


def _proc_frame_for_saver(filt, saver):
    """Payload for processed.mkv, matching what this saver declared it wants.

    P7J: the processed output is normally the COLOUR view. But the payload has to
    follow `saver.rec_mode`, the same way `_raw_frame_for_saver` does, rather than
    always being BGR. Returning BGR unconditionally made every gray8 processed
    saver receive three bytes per pixel into a one-byte-per-pixel spool, and the
    spool correctly refused every frame. The saver's declared mode is the single
    source of truth for the stride, so the producer must respect it.
    """
    if getattr(saver, "rec_mode", "bgr24") != "bgr24":
        if filt.dtype == np.uint16:
            return (filt >> 4).astype(np.uint8)
        return as_gray(filt)
    return _compose_processed_bgr(filt)


# ── Recording threads (P7H, split per saver in Phase 3) ────────────────────
# Recording used to be a bus subscriber, so both spool writes ran inside the
# FILTER thread's turn -- which put disk work back on the thread that 7C/7D
# existed to keep clean, and gave recording latency a direct path into the
# capture ceiling. It then had its own thread, but ONE thread served BOTH
# savers, round-robin.
#
# PHASE 3: one thread per saver. The round-robin could not fix this, because the
# two outputs are not comparable units of work. Measured live at 434 fps on
# 1936x442:
#
#   Recording/raw_spool    0.34 ms   the science copy, 0.82 MB of gray
#   Recording/proc_spool   11.37 ms  the operator view, 2.45 MB of BGR plus a
#                                    full overlay composition
#
# against a 2.30 ms frame budget. At ~340 processed fps that is ~3.9 cores of
# overlay work on the single shared thread, which is what starved the raw feed
# and cost ~9000 refused frames per 25 s. No weighting of slices fixes it: the
# derived view and the deliverable must not be competing for one thread at all.
#
# The invariant the round-robin existed to protect is preserved explicitly, not
# by scheduling luck: a processed frame is never encoded before data.csv holds a
# row for its own source_frame. The raw thread publishes how far the CSV has got
# (`state.rec_csv_max_frame`) and the processed thread waits for it.
_REC_IDLE_WAIT = 0.002
# Per-pass ceiling on one drain. The round-robin between the two feeds is gone
# with the shared thread; what is left is how many frames one thread claims per
# wake-up, which exists so a producer cannot be locked out of the GIL while the
# other feed waits.
_REC_MAX_PER_PASS = 4096
# The in-flight stop finalisation, created by record_stop and owned by no HTTP
# request. None when nothing is stopping.
_record_finalize_task = None
# PHASE 3: how long the processed thread will wait for data.csv to reach a
# frame's source_frame. Generous -- the raw thread runs ~3x faster per frame --
# but bounded, so a dead or stalled raw thread drops processed frames rather
# than parking the other feeder thread indefinitely.
_REC_CSV_WAIT_MAX = 2.0
_rec_stop = threading.Event()
_rec_thread = None
_rec_proc_thread = None
_rec_thread_lock = threading.Lock()
# P7I: lowest source_frame belonging to the CURRENT session, set by the RAW
# drain and cleared by record_start. Filtered frames older than this were
# captured before the operator pressed Record.
_rec_first_source = None


def _drain_raw_feed() -> int:
    """One pass over the RAW feed only. Returns how many frames were handled.

    This is the science copy: raw.mkv and data.csv. It runs on its own thread so
    that however expensive the processed view's overlay composition becomes, it
    cannot take the deliverable's frames with it.

    `state.rec_csv_max_frame` is published here as each CSV row is written. It is
    the handshake the processed thread waits on, replacing the scheduling luck
    the old shared round-robin relied on.
    """
    from .state import Q_rec_raw, rec_feed_release
    handled = 0
    # P7I: the first source_frame this session actually recorded. Q_filt is
    # single-slot and can already be holding a frame captured BEFORE the operator
    # pressed Record; that put a frame in processed.mkv that raw.mkv and data.csv
    # had never seen. A module global, NOT a local: this runs for the life of the
    # session, and a local would reset each pass and discard every frame it had
    # just recorded. Measured: that threw away 123 real frames at full height.
    global _rec_first_source
    while handled < _REC_MAX_PER_PASS:
        try:
            raw, n, size, t_grab_ns = Q_rec_raw.get_nowait()
        except queue.Empty:
            break
        handled += 1
        if _rec_first_source is None or n < _rec_first_source:
            _rec_first_source = n
        try:
            state.worker_ticks += 1
            t_r = time.perf_counter()
            if _raw_saver is not None:
                gray = _raw_frame_for_saver(raw, _raw_saver)
                if gray is not None:
                    state.worker_rec_attempts += 1
                    _raw_saver.write_frame(gray, n)
            # data.csv is written HERE, off the capture feed, so it logs at
            # true source rate. It used to subscribe to the filtered bus,
            # which meant it logged at the FILTER rate and missed every frame
            # the filter pool dropped -- contradicting its own docstring.
            if _datalogger is not None:
                _datalogger.on_frame(raw, source_frame=n, perf_ns=t_grab_ns)
                if n is not None and n > state.rec_csv_max_frame:
                    state.rec_csv_max_frame = n
            timings.record("Recording", "raw_spool",
                           (time.perf_counter() - t_r) * 1000.0)
        finally:
            rec_feed_release("raw", size)
    return handled


# ── M1: compose worker plumbing ─────────────────────────────────────────
# processed.mkv's overlay (GRAY2BGR + ROI + trackers) costs ~12 ms/frame on a
# real scene when run on a THREAD -- its Python bytecode starves the capture
# thread's 1.77 ms turn through the GIL, and capture falls from 565 to ~356
# fps. So the compose runs in a separate PROCESS (app/composeproc.py), fed
# through shared-memory rings; a process's bytecode runs on its own core and
# cannot contend for this one's GIL. The inline path below is the FALLBACK:
# the identical drawing (same app/overlay.compose_bgr, same spec), so a dead
# worker degrades the recording to pre-M1 performance, never to a lost frame.
# ── Option B: 30 fps in-process overlay composition ─────────────────────
# processed.mkv is an operator visual reference, sampled at 30 fps on the
# filter thread. At 30 fps, in-process compose (via app/overlay.py) takes only
# ~60 ms/s of CPU (6% of one core), leaving 94% of the core completely free
# for the capture thread, filter pipeline, and tracker thread.



def _drain_filtered_feed() -> int:
    """One pass over the FILTERED feed only. Returns how many frames were handled.

    The operator view: a derived artefact. It gets its own thread precisely
    because its cost per frame (a full BGR inflate plus the whole overlay) is
    an order of magnitude above the science copy's, and the two must not share a
    thread for that reason to matter.

    Two frames are deliberately NOT recorded, both of which used to be:
      * a frame older than the session's first recorded `source_frame`, which
        was captured before the operator pressed Record;
      * a frame whose `source_frame` has no data.csv row yet. The old shared
        round-robin protected this by ordering; with independent threads it is
        protected explicitly, by waiting for the raw thread to publish that it
        has passed that index. A timeout keeps it from deadlocking if the raw
        side dies -- the frame is then dropped and counted, not waited on
        forever.
    """
    from .state import Q_rec_filt, rec_feed_release
    handled = 0
    while handled < _REC_MAX_PER_PASS:
        try:
            filt, n, size, _ = Q_rec_filt.get_nowait()
        except queue.Empty:
            break
        handled += 1
        try:
            t_p = time.perf_counter()
            t_csv = 0.0
            # `n is None` is a frame that arrived with no capture index. It
            # cannot be joined to a data.csv row, so it is not recordable;
            # comparing it raised TypeError and killed the recording thread.
            if _proc_saver is not None and n is not None \
                    and _rec_first_source is not None and n >= _rec_first_source:
                # Wait for the CSV to catch up, so processed.mkv never cites a
                # source frame data.csv has not recorded. Bounded, because a
                # dead raw thread must not park this one forever. Timed
                # separately: a 60 ms figure under "Processed save" that is
                # really this handshake reads as a slow encoder when it is a
                # scheduling wait.
                t_w = time.perf_counter()
                waited = 0.0
                while state.rec_csv_max_frame < n and waited < _REC_CSV_WAIT_MAX:
                    time.sleep(0.001)
                    waited += 0.001
                t_csv = (time.perf_counter() - t_w) * 1000.0
                if state.rec_csv_max_frame >= n:
                    processed = _proc_frame_for_saver(filt, _proc_saver)
                    if processed is not None:
                        _proc_saver.write_frame(processed, n)
            timings.record("Recording", "proc_csvwait", t_csv)
            timings.record("Recording", "proc_compose",
                           (time.perf_counter() - t_p) * 1000.0 - t_csv)
            timings.record("Recording", "proc_spool",
                           (time.perf_counter() - t_p) * 1000.0)
        finally:
            rec_feed_release("filtered", size)
    return handled


def _recording_loop():
    """The RAW thread: drains Q_rec_raw, writes raw.mkv and data.csv."""
    from .state import Q_rec_raw
    while True:
        handled = _drain_raw_feed()
        if _rec_stop.is_set():
            # Drain what the producer already enqueued, then leave. The feed is
            # read once more by record_stop after the join, so a frame that
            # raced the stop flag is still written rather than lost.
            if Q_rec_raw.empty():
                break
            continue
        if not handled:
            time.sleep(_REC_IDLE_WAIT)


def _proc_recording_loop():
    """The PROCESSED thread: drains Q_rec_filt, writes processed.mkv."""
    from .state import Q_rec_filt
    while True:
        handled = _drain_filtered_feed()
        if _rec_stop.is_set():
            if Q_rec_filt.empty():
                break
            continue
        if not handled:
            time.sleep(_REC_IDLE_WAIT)


def start_recording_thread():
    global _rec_thread, _rec_proc_thread
    with _rec_thread_lock:
        if _rec_thread is not None:
            return
        _rec_stop.clear()
        _rec_thread = threading.Thread(target=_recording_loop,
                                       name="recording-raw", daemon=True)
        _rec_proc_thread = threading.Thread(target=_proc_recording_loop,
                                            name="recording-processed",
                                            daemon=True)
        _rec_thread.start()
        _rec_proc_thread.start()


def stop_recording_thread(timeout: float = 15.0, settle: float = 2.0):
    global _rec_thread, _rec_proc_thread
    with _rec_thread_lock:
        _rec_stop.set()
        raw_thread, _rec_thread = _rec_thread, None
        proc_thread, _rec_proc_thread = _rec_proc_thread, None
    me = threading.current_thread()
    alive = []
    for th in (raw_thread, proc_thread):
        if th is not None and th is not me:
            th.join(timeout=timeout)
            if th.is_alive():
                alive.append(th.name)
    if alive:
        # A recorder thread that outlived its join is STILL DRAINING. Running
        # the settle pass below from this thread would have two consumers
        # pulling the same FIFO, and each would take whatever it reached first.
        # That does not corrupt any frame -- `source_frame` travels with the
        # payload, so every row still points at the right capture frame -- but it
        # does put processed.mkv's frames out of capture order. Measured: 175 of
        # 6526 entries backwards. The join timeout is the symptom; two consumers
        # on one queue is the cause.
        print(f"[record] recorder thread(s) still draining after {timeout}s "
              f"({', '.join(alive)}); skipping the concurrent settle pass so "
              f"the feeds keep a single consumer", flush=True)
        return
    # The producers are stopped, but the FILTER thread is still a live producer:
    # it may be mid-turn on the last frame, and it enqueues to the filtered feed
    # only when that turn completes. A single drain here therefore raced it and
    # orphaned exactly the final frame -- processed.mkv came out one frame short
    # of data.csv and raw.mkv every time. So drain until BOTH feeds have been
    # empty across two consecutive passes, which cannot happen while the filter
    # thread still owes us a frame.
    from .state import Q_rec_raw, Q_rec_filt
    end = time.monotonic() + settle
    clean = 0
    while time.monotonic() < end and clean < 2:
        _drain_raw_feed()
        _drain_filtered_feed()
        if Q_rec_raw.empty() and Q_rec_filt.empty():
            clean += 1
        else:
            clean = 0
        time.sleep(0.005)


# ── Tracker thread (P7D) ───────────────────────────────────────────────
# Drains Q_filt. This is the second thread hop, and the one that mattered:
# wall detection measured 5-9 ms/frame full-frame, so while it ran inline it
# capped everything upstream of it. On its own thread a slow tracker costs
# tracker latency and nothing else -- capture keeps its ceiling either way.
#
# The tracker rate is measured and reported SEPARATELY from the capture rate.
# The pool is drop-oldest by design, so the tracker legitimately runs slower
# than the camera while the capture number stays untouched; reporting one as
# the other would be a confidently wrong figure.
_TRACKER_IDLE_WAIT = 0.002
_tracker_stop = threading.Event()
_tracker_thread = None
_tracker_stop_lock = threading.Lock()
_tracker_count = 0
_tracker_total = 0
_tracker_started = time.monotonic()


def _tracker_loop():
    global _tracker_count
    while not _tracker_stop.is_set():
        item = Q_filt.take()
        if item is None:
            _tracker_stop.wait(_TRACKER_IDLE_WAIT)
            continue
        frame, source_frame_n = item
        try:
            if not _tracker_engine.has_active():
                continue
            # P7E: the tracker thread's own total, so its per-tracker rows have
            # something to reconcile against. Without it a slow tracker was
            # invisible in the sum and invisible in the budget.
            t_trk = time.perf_counter()
            # Stamped with when the frame was GRABBED, not when this thread got
            # to it: speeds are distances over the time between frames.
            results = _tracker_engine.process(
                frame, timestamp=frame_capture_time(source_frame_n),
                frame_idx=source_frame_n)
            timings.record("Total", "track_total",
                           (time.perf_counter() - t_trk) * 1000.0)
            _tracker_count += 1
            _grid.on_tracker(results)
            for r in results:
                if r.edge_event and _main_loop is not None:
                    _main_loop.call_soon_threadsafe(
                        lambda result=r: asyncio.create_task(_handle_edge_event(result)))
        except Exception:
            # One bad frame must not end the thread: the failure is invisible
            # from the browser (tracking silently stops) and persists until the
            # process restarts. TrackerEngine already catches per-tracker
            # errors, so this only catches faults in the surrounding code.
            import traceback
            traceback.print_exc()


def _publish_tracker_rate():
    """Tracker rate, on its own window, never merged with the capture rate.

    The counter is WINDOWED and reset here. Keeping it cumulative and dividing
    by the elapsed time since the last publish is a rate that grows without
    bound: the first report is honest, the second double-counts the first
    window, and by the tenth it reports a running multiple of the true rate.
    Measured 3312 fps against a 126 fps camera -- the camera cannot deliver
    that, so the number was arithmetic, not measurement.
    """
    global _tracker_started, _tracker_count, _tracker_total
    elapsed = max(time.monotonic() - _tracker_started, 1e-9)
    with state_lock:
        state.fps_tracker = _tracker_count / elapsed
        _tracker_total += _tracker_count
        state.frames_tracked = _tracker_total
    _tracker_started = time.monotonic()
    _tracker_count = 0


def start_tracker_thread():
    global _tracker_thread
    with _tracker_stop_lock:
        if _tracker_thread is not None and _tracker_thread.is_alive():
            return
        _tracker_stop.clear()
        _tracker_thread = threading.Thread(
            target=_tracker_loop, name="tracker", daemon=True)
        _tracker_thread.start()


def stop_tracker_thread():
    global _tracker_thread
    with _tracker_stop_lock:
        _tracker_stop.set()
        thread, _tracker_thread = _tracker_thread, None
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=1.0)


async def _handle_edge_event(result):
    """Run enabled script actions without blocking the UI/event loop."""
    tracker = _tracker_engine.get_tracker(result.tracker_name)
    if not tracker:
        return
    for action in tracker.actions:
        if not action.enabled or not action.command or action.edge not in (result.edge_event, "both"):
            continue
        tracker.last_action = f"{result.edge_event}:{action.target}:{action.command}"
        if action.target == "script":
            try:
                # An Array-wise job owns the script engine for its whole run:
                # a tracker script started between two cells would make the
                # next cell's script fail as "already running".
                if _script_engine.running or _grid.busy:
                    continue
                commands = await asyncio.to_thread(_load_script_cached, action.command)
                # P24: start pred_wait's clock HERE, at the edge, not inside
                # run(). The two are separated by the create_task hop and whatever
                # else the loop is doing , and pred_wait exists precisely to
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
    # P7H: recording is NOT a bus subscriber. It has its own thread and its own
    # two feeds (see _recording_loop), so the filter thread carries no disk work.