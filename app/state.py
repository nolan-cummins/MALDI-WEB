"""Shared application state + event bus + frame broadcasting."""
from __future__ import annotations
import time, json, threading
import numpy as np
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class DeviceStatus:
    camera: str = "disconnected"
    pumps: str = "disconnected"
    stage: str = "disconnected"
    model: str = "disabled"

@dataclass
class AppState:
    recording: bool = False
    record_progress: float = 0.0
    # P21: recording is lossless, so stopping means "finish encoding what is
    # already captured", which takes real time at 2.35 MB/frame. This is the
    # gap between the operator pressing Stop and the file being final. The UI
    # keeps Record disabled while it is true and shows the frames remaining.
    record_draining: bool = False
    record_backlog: int = 0
    fps: float = 0.0
    fps_nominal: float = 0.0
    fps_measured: float = 0.0
    filter_timings_ms: float = 0.0
    frames_dropped: int = 0
    pump_pressures: list[float | None] = field(default_factory=lambda: [None, None])
    pump_setpoints: list[float] = field(default_factory=lambda: [0.0, 0.0])
    stage_x: float | None = None
    stage_y: float | None = None
    stage_z: float | None = None
    stage_desired_x: float = 0.0
    stage_desired_y: float = 0.0
    stage_desired_z: float = 0.0
    stage_settings: dict = field(default_factory=lambda: {
        axis: {"speed": 1000, "accel": 500, "stepsize": 100} for axis in ("x", "y", "z")
    })
    source_type: str = "unavailable"
    source_path: str | None = None
    # Bumped on every source switch. A producer thread captures it when it starts
    # and stops writing source-scoped fields once it no longer matches, so a
    # straggling frame from a just-stopped source cannot overwrite the new
    # source's state (e.g. a stale frame counter after video -> live).
    source_token: int = 0
    video_paused: bool = False
    video_frame: int = 0
    video_total_frames: int = 0
    video_duration: float = 0.0
    # Playback rate currently in force for a video source (1.0 = real time).
    # Kept in state rather than read off the loader so the UI can render the
    # control's current value after a reload, exactly as it does for `paused`.
    video_speed: float = 1.0
    devices: DeviceStatus = field(default_factory=DeviceStatus)
    camera_exposure: int = 100
    camera_gain: int = 0
    clahe_enabled: bool = False
    last_error: str = ""
    log_lines: list[str] = field(default_factory=list)
    watchdog: dict = field(default_factory=dict)
    worker_ticks: int = 0
    worker_rec_attempts: int = 0
    frame_w: int = 0
    frame_h: int = 0

    def to_json(self) -> str:
        def rounded(value, digits=2):
            return None if value is None else round(value, digits)
        d = {
            "recording": self.recording,
            "record_progress": self.record_progress,
            "record_draining": self.record_draining,
            "record_backlog": self.record_backlog,
            "fps": round(self.fps, 1),
            "fps_nominal": round(self.fps_nominal, 1),
            "fps_measured": round(self.fps_measured, 1),
            # P24: this counter has been bumped on every stream connect and
            # disconnect since it was introduced, but never appeared in
            # /api/state, so a live client count was unreachable from outside.
            "frame_consumers": frame_consumer_count(),
            "filter_timings_ms": round(self.filter_timings_ms, 1),
            "frames_dropped": self.frames_dropped,
            "pump_pressures": [rounded(p) for p in self.pump_pressures],
            "pump_setpoints": [round(p, 1) for p in self.pump_setpoints],
            "stage": {"x": rounded(self.stage_x), "y": rounded(self.stage_y), "z": rounded(self.stage_z),
                      "desired": {"x": self.stage_desired_x, "y": self.stage_desired_y, "z": self.stage_desired_z},
                      "settings": self.stage_settings},
            "source": {"type": self.source_type, "path": self.source_path, "video_paused": self.video_paused,
                       "frame": self.video_frame, "total_frames": self.video_total_frames,
                       "duration": round(self.video_duration, 3),
                       "speed": self.video_speed},
            "devices": {"camera": self.devices.camera, "pumps": self.devices.pumps, "stage": self.devices.stage},
            "camera_exposure": self.camera_exposure,
            "camera_gain": self.camera_gain,
            "clahe_enabled": self.clahe_enabled,
            "last_error": self.last_error,
            "watchdog": self.watchdog,
            "worker_ticks": self.worker_ticks,
            "rec_attempts": self.worker_rec_attempts,
            "frame_w": self.frame_w,
            "frame_h": self.frame_h,
        }
        return json.dumps(d)


class EventBus:
    """Simple pub/sub bus for state changes."""
    def __init__(self):
        self._subscribers: dict[str, list] = {}
        self._lock = threading.Lock()

    def on(self, event: str, callback):
        with self._lock:
            self._subscribers.setdefault(event, []).append(callback)

    def off(self, event: str, callback):
        with self._lock:
            self._subscribers.get(event, []).remove(callback)

    def emit(self, event: str, *args, **kwargs):
        with self._lock:
            subs = list(self._subscribers.get(event, []))
        for cb in subs:
            try:
                cb(*args, **kwargs)
            except Exception as e:
                import traceback
                print(f"EventBus error in {event}: {e!r}")
                traceback.print_exc()


# Global singletons
state = AppState()
bus = EventBus()
state_lock = threading.Lock()

# Raw 12-bit frame stash for recording (8-bit filtered frame is broadcast)
import threading as _th
_raw16_lock = _th.Lock()
_raw16_frame = None

def set_raw16_frame(frame):
    global _raw16_frame
    with _raw16_lock:
        _raw16_frame = frame

def get_raw16_frame():
    with _raw16_lock:
        return None if _raw16_frame is None else _raw16_frame.copy()

# The pre-filter 8-bit frame, for consumers that must see the scene rather than
# the view (array wall detection). A reference, NOT a copy: this is called on the
# 100 Hz producer path and a 2.3 Mpixel copy per frame is real CPU. Safe because
# ingest_frame hands us a freshly allocated downconverted array each frame and
# never mutates it afterwards — the same trade histogram_frame() already makes.
_raw_frame = None

def set_raw_frame(frame):
    global _raw_frame
    _raw_frame = frame

def get_raw_frame():
    return _raw_frame

# Frame broadcast: asyncio queues per registered WS client
_frame_queues: list = []
_frame_queues_lock = threading.Lock()

def register_frame_queue(q):
    with _frame_queues_lock:
        _frame_queues.append(q)
    _bump_frame_consumers(1)
    _ensure_display_ticker()  # someone is watching frames; make sure the ticker runs

def unregister_frame_queue(q):
    with _frame_queues_lock:
        removed = q in _frame_queues
        if removed:
            _frame_queues.remove(q)
    if removed:  # only a queue we actually counted must decrement
        _release_frame_consumer()

# Number of live display consumers. The ticker is stopped entirely when this
# reaches zero, so an idle app costs nothing: encoding costs ~3.6 ms/frame,
# which is a third of the 100 fps budget for a 1936x1216 source, and with nobody
# watching it is pure waste.
_frame_consumers = 0
_frame_consumers_lock = threading.Lock()

def _bump_frame_consumers(delta):
    global _frame_consumers
    with _frame_consumers_lock:
        _frame_consumers = max(0, _frame_consumers + delta)

def register_frame_consumer():
    _bump_frame_consumers(1)
    _ensure_display_ticker()

def _release_frame_consumer():
    """Drop one consumer, stopping the ticker once nobody is watching.

    Both entry points (`/ws` and `/stream.mjpeg`) go through here. They used to
    each roll their own unregister, and only the MJPEG one knew to stop the
    ticker -- so a session that ever opened `/ws` alone left it running for the
    lifetime of the process.
    """
    global _display_thread
    _bump_frame_consumers(-1)
    if frame_consumer_count() > 0:
        return
    _display_stop.set()
    with _display_lock:
        thread, _display_thread = _display_thread, None
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=1.0)

# Back-compat alias for the MJPEG route's historical name.
unregister_frame_consumer = _release_frame_consumer

def frame_consumer_count() -> int:
    with _frame_consumers_lock:
        return _frame_consumers

# Latest frame cache (for screenshot / recording / trackers)
_latest_frame = None
_latest_frame_lock = threading.Lock()

def get_latest_frame():
    """Return a copy of the most recent broadcast frame, or None."""
    with _latest_frame_lock:
        return None if _latest_frame is None else _latest_frame.copy()

def peek_latest_frame():
    """Return the stored frame *by reference* for read-only consumers.

    The producer replaces `_latest_frame` wholesale rather than mutating it in
    place, so a concurrent reader is safe. Copying a 1936x1216 BGR frame costs
    ~7 MB per call, which is why the 30 Hz histogram poll uses this instead.
    Callers must treat the result as immutable.
    """
    with _latest_frame_lock:
        return _latest_frame

# Display JPEG: encoded on a dedicated ticker thread, not the capture thread.
#
# Three defects motivated this, in the order they were found:
#   1. Encoding per consumer made the cost O(clients): 100 -> 53.6 fps at 8
#      sessions, 100 -> 26.0 fps at 24. Fixed by encoding once and sharing.
#   2. Gating that single encode to 30 Hz *on the producer* fixed contention but
#      quantized delivery: the gate was tested once per 10 ms source frame, so a
#      33.3 ms target became "every 4th frame" = 40 ms = 25 Hz. A gate can only
#      ever deliver rates the source rate divides evenly.
#
# So the cadence lives in a thread of its own. Every DISPLAY_INTERVAL it grabs
# the newest frame the producer has published and encodes exactly that one.
# The source rate and the display rate become fully independent: 100 Hz source
# still yields 30.0 Hz (or any other rate) to the viewer, and the capture
# thread does no JPEG work at all.
DISPLAY_HZ = 30.0
DISPLAY_INTERVAL = 1.0 / DISPLAY_HZ

_display_jpeg = None
_display_jpeg_lock = threading.Lock()
# Bumped on every published encode so a consumer can tell a genuinely new image
# from a repeat. With a ticker this only matters when the source is slower than
# DISPLAY_HZ and a tick finds no new frame to encode.
_display_jpeg_version = 0
# Identity of the last frame encoded, as a strong reference. Comparing against
# the object itself (not `id()`) is exact: the producer replaces the frame
# wholesale, so a new object always means a new frame, and holding the reference
# stops the allocator from recycling the id underneath us.
_last_encoded_frame = None

# The ticker thread, started when the first viewer connects and stopped when
# the last one leaves. It exists only while somebody is watching.
_display_thread = None
_display_stop = threading.Event()
_display_lock = threading.Lock()


def get_display_snapshot():
    """Return `(published_bytes, version)` for the current display JPEG.

    `version` advances only when a genuinely new image was encoded, so a
    consumer can suppress the duplicate deliveries a cadence-capped encode
    would otherwise produce on every source frame.
    """
    with _display_jpeg_lock:
        return _display_jpeg, _display_jpeg_version


def _encode_display_jpeg(frame_bgr) -> bytes | None:
    """Downscale + JPEG-encode one frame and publish it. No cadence gate.

    The caller (the ticker) has already decided this frame is the one to show.
    """
    global _display_jpeg, _display_jpeg_version, _last_encoded_frame
    import cv2
    if frame_bgr is None:
        return None
    if frame_bgr.dtype == np.uint16:
        display = (frame_bgr >> 8).astype(np.uint8)  # MSB-aligned 12-bit >>8 (Qt parity)
    else:
        display = frame_bgr
    h, w = display.shape[:2]
    scale = min(960 / w, 600 / h, 1.0)
    if scale < 1.0:
        new_w, new_h = int(w * scale), int(h * scale)
        display = cv2.resize(display, (new_w, new_h), interpolation=cv2.INTER_NEAREST)
    ret, jpg = cv2.imencode('.jpg', display, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
    if not ret:
        return None
    jpg_bytes = jpg.tobytes()
    with _display_jpeg_lock:
        _display_jpeg = jpg_bytes
        _display_jpeg_version += 1
        # Strong ref: keeps identity comparison exact and stops `id()` recycling
        # from making a brand-new frame look like the one we just encoded.
        _last_encoded_frame = frame_bgr
    return jpg_bytes


def source_is_deliberately_idle() -> bool:
    """True when a source is intentionally producing nothing (a paused video).

    A paused video is a *live* stream showing a still frame, so its silence must
    not be read as a dead camera. Distinguishing "paused" from "stalled" is what
    lets a held frame keep flowing at the display cadence while a genuinely dead
    source still falls through to the no-signal placeholder.
    """
    with state_lock:
        return bool(state.source_type == "video" and state.video_paused)


def _display_tick_loop():
    """Publish the newest available frame, once per DISPLAY_INTERVAL.

    The producer thread does no JPEG work. This thread wakes on its own cadence,
    takes whatever the latest published frame happens to be, and encodes exactly
    that one. So the viewer always gets the frame closest to its 33 ms deadline
    rather than a frame chosen by whichever source frames happened to divide the
    interval.

    This thread is also the *pacer* of delivery: it emits `display_tick` once per
    interval for consumers to fan out. Driving delivery from the tick rather than
    from the producer's per-frame `frame` event is what makes a paused video keep
    a live 30 Hz cadence -- when the producer is halted it never emits `frame` at
    all, so a `frame`-driven fan-out has nothing to push and the stream falls back
    to a multi-second heartbeat resend.
    """
    # `_last_encoded_frame` is assigned at the end of this function, so it must
    # be declared global up front. Without this, Python treats the name as
    # function-local for the whole body and the read below raises
    # UnboundLocalError on the very first tick -- which killed the thread at
    # startup and left every client with a silent, stalled stream.
    global _last_encoded_frame
    while not _display_stop.is_set():
        if _display_stop.wait(DISPLAY_INTERVAL):
            break
        try:
            frame = peek_latest_frame()
            if frame is None:
                continue  # no signal at all yet
            if frame is _last_encoded_frame:
                # Already showing this exact frame. Re-publish it only when the
                # source is deliberately idle; otherwise stay quiet and let the
                # consumer's timeout path choose between "starved" and "no camera".
                if not source_is_deliberately_idle():
                    continue
            else:
                _encode_display_jpeg(frame)
            bus.emit("display_tick", get_display_snapshot()[0])
        except Exception as exc:
            # One bad frame must not end the ticker: that failure mode is
            # invisible from the browser (it just stops updating) and persists
            # until the process restarts.
            print(f"[display-ticker] tick failed, continuing: {exc}", flush=True)
    with _display_jpeg_lock:
        _last_encoded_frame = None


def _ensure_display_ticker():
    """Start the ticker on the first viewer; leave it running for the next one."""
    global _display_thread
    with _display_lock:
        if _display_thread is not None and _display_thread.is_alive():
            return
        _display_stop.clear()
        _display_thread = threading.Thread(
            target=_display_tick_loop, name="display-ticker", daemon=True)
        _display_thread.start()

def update_latest_frame(frame_bgr):
    """Cache the newest frame for screenshot/histogram/recording consumers.

    Stores the reference, not a copy. The producer thread owns `frame_bgr` for
    its whole lifetime and only ever rebinds this slot, so a reader holding the
    previous reference is unaffected by the next frame. The copy this used to
    make cost 2.2 ms/frame (7 MB memcpy) on the hot capture path.
    """
    global _latest_frame
    with _latest_frame_lock:
        _latest_frame = frame_bgr
    if frame_bgr is not None:
        state.frame_w, state.frame_h = frame_bgr.shape[1], frame_bgr.shape[0]

_last_fanned_version = -1
# Monotonic count of source frames, independent of the process lifetime. It is the
# join key between a CSV row and a video frame: the recorder samples the frame
# event at the requested recording fps while the CSV logs at the source rate, so
# the two counters diverge by design and neither is usable as the other's index.
_source_frame_n = 0


def broadcast_frame(frame_bgr):
    """Publish the frame for full-rate consumers, then fan out display bytes.

    This runs on the capture thread and deliberately does *no* JPEG work. Two
    different rates leave here:

      * `bus.emit` fires per source frame, at 100 Hz. The trackers, the recorder
        and the histogram all subscribe to it and must see every frame.
      * `_frame_queues` carries the display JPEG, which the ticker thread encodes
        on its own 30 Hz cadence. Handing out whatever happens to be published at
        this instant is exactly the "send the frame closest to my deadline"
        behaviour, and the version guard drops the repeats.
    """
    global _last_fanned_version, _source_frame_n
    update_latest_frame(frame_bgr)
    if frame_bgr is not None:
        _source_frame_n += 1
    # The source frame index travels with the payload. The recorder samples this
    # same event at the RECORDING rate (30 fps) while the CSV logs at the SOURCE
    # rate (100 Hz), so a CSV row's own counter can never be used to find the
    # matching video frame — the two counters are unrelated. This one is.
    bus.emit("frame", frame_bgr, _source_frame_n)
    with _frame_queues_lock:
        queues = list(_frame_queues)
    if not queues:
        return
    published, version = get_display_snapshot()
    if not published or version == _last_fanned_version:
        return
    _last_fanned_version = version
    for q in queues:
        try:
            q.put_nowait(published)
        except Exception:
            pass  # drop frame if queue full
