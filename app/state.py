"""Shared application state + event bus + frame broadcasting."""
from __future__ import annotations
import time, json, threading, queue
import numpy as np
from dataclasses import dataclass, field
from typing import Optional


def json_safe(obj):
    """`obj` with every non-finite float replaced by None, for the browser.

    Python's json writes NaN and Infinity as bare tokens, which are not JSON:
    the browser's JSON.parse throws on the whole message. A pump or stage that
    reads NaN until it is ready therefore froze every state update, including
    the frame size the canvas needs to map clicks to frame pixels, so ROIs and
    gates drawn in that window landed at the preview JPEG's scale (about half).
    numpy scalars and arrays are converted too, since they are not JSON either.
    """
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if isinstance(obj, dict):
        return {k: json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    if isinstance(obj, np.generic):
        return json_safe(obj.item())
    if isinstance(obj, np.ndarray):
        return json_safe(obj.tolist())
    return obj


def dumps_strict(obj, **kw) -> str:
    """json.dumps that always yields valid JSON (see json_safe). The common case
    (nothing to fix) costs one ordinary dumps; the walk only runs on a miss."""
    try:
        return json.dumps(obj, allow_nan=False, **kw)
    except (ValueError, TypeError):
        return json.dumps(json_safe(obj), allow_nan=False, **kw)


@dataclass
class DeviceStatus:
    camera: str = "disconnected"
    pumps: str = "disconnected"
    stage: str = "disconnected"
    model: str = "disabled"

@dataclass
class AppState:
    recording: bool = False
    # The open Array-wise clip, or None. Read once per frame by the capture
    # thread; set and cleared by app/cliprec.py. Not part of to_dict().
    rec_clip: object = None
    record_progress: float = 0.0
    # P21: recording is lossless, so stopping means "finish encoding what is
    # already captured", which takes real time at 2.35 MB/frame. This is the
    # gap between the operator pressing Stop and the file being final. The UI
    # keeps Record disabled while it is true and shows the frames remaining.
    record_draining: bool = False
    record_backlog: int = 0
    # PHASE 1: frames handed to the raw saver so far this session, which is the
    # "M captured" half of the progress line. `record_backlog` is what is still
    # OUTSTANDING, and the UI used to label that number "captured frames" -- the
    # exact inverse. Both are needed to say anything true about progress.
    record_captured: int = 0
    # PHASE 3: how far data.csv has got, published by the RAW recording thread
    # after each row. The PROCESSED thread waits for this before encoding a
    # frame, so processed.mkv can never cite a source frame the CSV has not
    # recorded. With one shared drain that was guaranteed by round-robin
    # ordering; with a thread per saver it has to be stated explicitly.
    rec_csv_max_frame: int = 0
    fps: float = 0.0
    fps_nominal: float = 0.0
    fps_measured: float = 0.0
    # P7D: the tracker rate, measured on its own window. NEVER merged with
    # fps_measured: the tracker pool is drop-oldest, so the tracker legitimately
    # runs below the capture rate while capture is unaffected, and quoting one
    # as the other would be a confidently wrong number.
    fps_tracker: float = 0.0
    frames_tracked: int = 0
    filter_timings_ms: float = 0.0
    frames_dropped: int = 0
    # P7C: frames lost at the thread hop because the consumer fell a slot
    # behind. Separate from `frames_dropped` (the driver's own count of sensor
    # frames never retrieved) and from the savers' `skipped` (deliberate fps
    # resampling) and `dropped` (loss after a saver accepted a frame). Reported
    # so a recording that quietly lost frames cannot still claim
    # no_frames_dropped: true.
    pool_drops_raw: int = 0
    pool_drops_filtered: int = 0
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
    # The depth the camera actually negotiated, read back from the device after
    # Open rather than assumed from the request , a camera that only offers one
    # format would otherwise leave the rest of the app believing otherwise.
    camera_bit_depth: int = 8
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
            "record_captured": self.record_captured,
            "rec_csv_max_frame": self.rec_csv_max_frame,
            "fps": round(self.fps, 1),
            "fps_nominal": round(self.fps_nominal, 1),
            "fps_measured": round(self.fps_measured, 1),
            "fps_tracker": round(self.fps_tracker, 1),
            "frames_tracked": self.frames_tracked,
            # P24: this counter has been bumped on every stream connect and
            # disconnect since it was introduced, but never appeared in
            # /api/state, so a live client count was unreachable from outside.
            "frame_consumers": frame_consumer_count(),
            "filter_timings_ms": round(self.filter_timings_ms, 1),
            "frames_dropped": self.frames_dropped,
            "pool_drops_raw": self.pool_drops_raw,
            "pool_drops_filtered": self.pool_drops_filtered,
            # P7H: the recorder's own feed health. Backlog is the live depth; a
            # non-zero *_full means frames were REFUSED at the queue bound, which
            # is real loss and must be visible from outside rather than only in
            # the manifest written at stop.
            "rec_raw_backlog": rec_feed_stats()["raw_backlog"],
            "rec_filt_backlog": rec_feed_stats()["filtered_backlog"],
            # MB as well as frames: the queue is bounded in BYTES, so a frame
            # count alone does not say how close it is to refusing anything.
            "rec_raw_backlog_mb": rec_feed_stats()["raw_backlog_mb"],
            "rec_filt_backlog_mb": rec_feed_stats()["filtered_backlog_mb"],
            "rec_feed_limit_mb": round(REC_FEED_MAX_BYTES / 1048576),
            "rec_raw_full": rec_feed_stats()["raw_full"],
            "rec_filt_full": rec_feed_stats()["filtered_full"],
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
            "camera_bit_depth": self.camera_bit_depth,
            "clahe_enabled": self.clahe_enabled,
            "last_error": self.last_error,
            "watchdog": self.watchdog,
            "worker_ticks": self.worker_ticks,
            "rec_attempts": self.worker_rec_attempts,
            "frame_w": self.frame_w,
            "frame_h": self.frame_h,
        }
        return dumps_strict(d)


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
# never mutates it afterwards , the same trade histogram_frame() already makes.
_raw_frame = None

def set_raw_frame(frame):
    global _raw_frame
    _raw_frame = frame

def get_raw_frame():
    return _raw_frame

# ── Frame pools (P7C) ─────────────────────────────────────────────────
# Single-slot, drop-oldest, one per thread hop. The producer NEVER blocks: if
# the consumer has not drained the previous frame, that frame is stale by
# definition and dropping it is the correct trade against stalling the capture
# thread. Bounded by construction -- a pool can hold at most one frame, so
# backlog cannot become unbounded RAM.
#
# The slot holds a REFERENCE to the array the capture thread already allocated.
# The enqueue is a pointer store, not a 2.35 MB memcpy, and that is the entire
# reason this split is free: a `.copy()` here would put ~388 MB/s back on the
# capture thread at the 165 fps ceiling. The capture thread must not mutate or
# reuse an array after enqueueing it.
#
# `source_frame_n` is stamped AT THE ENQUEUE, on the capture thread, and rides
# through both pools and both recorder feeds unchanged. It is the only join key
# between a data.csv row and an encoded video frame. P7H removed the saver's
# `_should_keep` rate governor, so an unstamped payload no longer changes which
# frames are kept -- but it still means the row cannot be matched to its frame,
# so every producer stamps it.
class FramePool:
    """One-slot drop-oldest hand-off between two threads."""

    __slots__ = ("name", "_lock", "_item", "_drops")

    def __init__(self, name: str):
        self.name = name
        self._lock = threading.Lock()
        self._item = None
        self._drops = 0

    def put(self, frame, source_frame_n: int) -> None:
        """Hand the newest frame over, discarding whatever was still waiting.

        The overwrite IS the drop-oldest policy: there is only ever one slot,
        so whatever it held is by definition older than what is arriving now.
        """
        with self._lock:
            if self._item is not None:
                self._drops += 1
            self._item = (frame, source_frame_n)

    def take(self):
        """Drain the slot, or None when it is empty. Never blocks."""
        with self._lock:
            item, self._item = self._item, None
            return item

    def clear(self) -> None:
        """Drop whatever is waiting. Used when the source is torn down."""
        with self._lock:
            self._item = None

    @property
    def drops(self) -> int:
        """Frames lost because the consumer fell a slot behind.

        Counted on the DROP path only, never on a normal hand-off, so a healthy
        run reads zero. This is the upstream analogue of the saver's `dropped`:
        it counts frames lost BEFORE the fps governor ever saw them, and stays
        separate from both `skipped` (deliberate resampling) and `dropped` (loss
        after the saver accepted a frame). Folding the three together produces a
        "lost frames" number that means nothing.
        """
        with self._lock:
            return self._drops

    def reset_drops(self) -> None:
        with self._lock:
            self._drops = 0


Q_raw = FramePool("raw")      # capture thread -> filter thread
Q_filt = FramePool("filtered")  # filter thread -> tracker thread


# ── P7H: the recorder's own feeds ─────────────────────────────────────
# The recorder needs EVERY frame, so it cannot share the two pools above: those
# are single-slot and each already has one consumer. A second consumer would race
# the first and the two would split the frames between them. Raising their
# maxsize would not fix it either -- a small ring with two consumers still does
# not guarantee each consumer sees every frame, so it converts a visible race
# into a silent probabilistic drop. The fan-out therefore happens at the
# producer, where both consumers are already known.
#
# These are deliberately BOUNDED, and the bound is a SAFETY VALVE rather than a
# working set. The real buffer is the per-saver DISK spool (video.py:Spool),
# which is unbounded and costs no RAM; the recording thread drains these promptly
# and the backlog stays near zero in steady state. A feed that actually fills
# means the disk cannot keep up, so it is counted and surfaced as a
# recording-integrity failure and NEVER silently discarded.
#
# The bound is in BYTES, not frames, and that distinction is the whole point. A
# frame-count bound is a RAM bound that varies by a factor of 24 across the
# depths this instrument supports: a 1936x1216 8-bit frame is 2.3 MB, the same
# frame at 12-bit is 4.7 MB, and 512 of the latter is 2.4 GB held in RAM purely
# as queue. Measured during 7G: the 12-bit full-height session peaked at a
# backlog of 352 frames, i.e. ~1.7 GB, while recording perfectly. A byte budget
# P7J: raised 768 MB -> 1.5 GB -> 4 GB. The host has 64 GB, and the point of a
# valve is to sit far from anything normal operation reaches, not to be
# tight. Steady state is 0-21 frames at 8-bit and ~170 at 12-bit, so 4 GB
# is ~900 12-bit frames and only fills if the disk truly stops keeping up.
REC_FEED_MAX_BYTES = 4096 * 1024 * 1024     # 4 GB per feed
# A secondary count cap, set far above anything a byte budget would allow at
# either depth. It is a backstop against a pathological producer of tiny frames
# (a 1x1 test pattern would otherwise queue a million of them), not the
# operating limit -- the byte budget above is what actually binds.
REC_FEED_MAX_FRAMES = 4096

Q_rec_raw = queue.Queue(maxsize=REC_FEED_MAX_FRAMES)   # capture -> recording
Q_rec_filt = queue.Queue(maxsize=REC_FEED_MAX_FRAMES)  # filter  -> recording
_rec_feed_bytes = {"raw": 0, "filtered": 0}
_rec_feed_full = {"raw": 0, "filtered": 0}
_rec_feed_lock = threading.Lock()
# How much a queued payload costs. numpy frames expose nbytes; a bare (h, w)
# spec does not, so fall back to a modest estimate rather than refusing.
_REC_BYTES_PER_MB = 1024 * 1024


def _payload_bytes(frame) -> int:
    n = getattr(frame, "nbytes", None)
    if n:
        return int(n)
    try:
        shape = getattr(frame, "shape", None)
        itemsize = getattr(getattr(frame, "dtype", None), "itemsize", 0)
        if shape and itemsize:
            return int(itemsize) * int(shape[0]) * int(shape[1])
    except Exception:
        pass
    return 1 * _REC_BYTES_PER_MB


def rec_feed_put(feed, frame, source_frame_n, t_grab_ns=None):
    """Hand a frame to the recorder. Returns False only if the feed was FULL.

    `t_grab_ns` is `time.perf_counter_ns()` taken by the capture thread when
    the frame arrived. It rides with the frame so data.csv states when the
    frame was CAPTURED, not when the recorder thread got round to it: under a
    backlog those differ by however long the frame queued.

    A False here is a hard failure, not a policy decision: it is counted so it
    shows up in the manifest and the UI rather than being absorbed. The frame is
    refused rather than the OLDEST being evicted: a recording that keeps the
    stale frame and loses the new one is worse than one that reports a gap.
    """
    q = Q_rec_raw if feed == "raw" else Q_rec_filt
    size = _payload_bytes(frame)
    with _rec_feed_lock:
        if _rec_feed_bytes[feed] + size > REC_FEED_MAX_BYTES:
            _rec_feed_full[feed] += 1
            return False
        _rec_feed_bytes[feed] += size
    try:
        q.put_nowait((frame, source_frame_n, size, t_grab_ns))
        return True
    except queue.Full:
        with _rec_feed_lock:
            _rec_feed_bytes[feed] -= size
            _rec_feed_full[feed] += 1
        return False


def rec_feed_release(feed, size):
    """Called by the recording thread once a queued payload has been handled."""
    with _rec_feed_lock:
        _rec_feed_bytes[feed] = max(0, _rec_feed_bytes[feed] - size)


def rec_feed_stats():
    """Backlog (count and MB) and full-count for both feeds."""
    with _rec_feed_lock:
        full = dict(_rec_feed_full)
        mb = {k: round(v / _REC_BYTES_PER_MB, 1) for k, v in _rec_feed_bytes.items()}
    return {"raw_backlog": Q_rec_raw.qsize(), "filtered_backlog": Q_rec_filt.qsize(),
            "raw_backlog_mb": mb["raw"], "filtered_backlog_mb": mb["filtered"],
            "raw_full": full["raw"], "filtered_full": full["filtered"]}


# ── Clip feed (Array-wise split recording) ──────────────────────
# A second, separate path from capture to disk, for recordings cut into one
# clip per grid cell. `state.rec_clip` is the gate: the capture thread sends a
# frame here only while it holds a clip, so opening and closing a clip is one
# attribute write and never waits on an encoder. See app/cliprec.py.
Q_rec_clip: queue.Queue = queue.Queue()
_rec_clip_bytes = 0


def rec_clip_put(clip, frame, source_frame_n, t_grab_ns) -> bool:
    """Queue a frame for `clip`. Never blocks: past the byte bound the frame is
    dropped and counted on the clip, which is then reported as lossy."""
    global _rec_clip_bytes
    size = _payload_bytes(frame)
    with _rec_feed_lock:
        if _rec_clip_bytes + size > REC_FEED_MAX_BYTES:
            clip.dropped += 1
            return False
        _rec_clip_bytes += size
    Q_rec_clip.put_nowait((clip, frame, source_frame_n, t_grab_ns, size))
    return True


def rec_clip_end(clip) -> None:
    """Mark the end of `clip` in the feed. It travels the same FIFO as the
    frames, so whoever drains it knows every frame of the clip came first."""
    Q_rec_clip.put_nowait((clip, None, None, None, 0))


def rec_clip_release(size: int) -> None:
    global _rec_clip_bytes
    with _rec_feed_lock:
        _rec_clip_bytes = max(0, _rec_clip_bytes - size)


def rec_feed_reset():
    """Zero the counters and discard the backlog. Used at session start."""
    with _rec_feed_lock:
        _rec_feed_full["raw"] = 0
        _rec_feed_full["filtered"] = 0
        _rec_feed_bytes["raw"] = 0
        _rec_feed_bytes["filtered"] = 0
    for q in (Q_rec_raw, Q_rec_filt):
        try:
            while True:
                q.get_nowait()
        except queue.Empty:
            pass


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
        # 12 -> 8 for DISPLAY ONLY. The array is 0..4095 (pylon is configured
        # LSB-aligned, see camera.py), so this is a genuine depth reduction by
        # four bits, not the MSB-aligned 16->8 shift this used to do. Nothing
        # else in the pipeline reduces: the raw 16-bit frame is kept intact for
        # 12-bit recording, and the filter chain and trackers all work natively
        # on 0..4095.
        display = (frame_bgr >> 4).astype(np.uint8)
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


def get_current_source_frame_n() -> int:
    return _source_frame_n


def next_source_frame_n() -> int:
    """Stamp and return the capture index for the frame being grabbed NOW.

    P7C: this moved out of `broadcast_frame`. Once capture and filter are split
    across two threads, the counter would increment on the filter thread -- one
    hop downstream of where the index has to be born -- so the value that
    travels with a payload could be minted by a thread that had already seen a
    later frame. It must be stamped at the grab, by the capture thread, and ride
    through both pools unchanged.
    """
    global _source_frame_n
    _source_frame_n += 1
    n = _source_frame_n
    # The moment of the grab, kept for a short while so a consumer several hops
    # downstream can still ask when its frame was captured. Measuring velocity
    # needs the time BETWEEN frames, and the time a frame reaches the tracker
    # (after the filters, the pool and a 2 ms poll) is not that.
    _capture_times[n] = time.perf_counter()
    _capture_times.pop(n - _CAPTURE_TIMES_KEPT, None)
    return n


_CAPTURE_TIMES_KEPT = 1024
_capture_times: dict[int, float] = {}


def frame_capture_time(source_frame_n) -> float | None:
    """perf_counter() at the grab of `source_frame_n`, or None if it has aged out."""
    if source_frame_n is None:
        return None
    return _capture_times.get(source_frame_n)


def broadcast_frame(frame_bgr, source_frame_n=None):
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
    global _last_fanned_version
    update_latest_frame(frame_bgr)
    # The source frame index travels with the payload. The recorder samples this
    # same event at the RECORDING rate (30 fps) while the CSV logs at the SOURCE
    # rate (100 Hz), so a CSV row's own counter can never be used to find the
    # matching video frame , the two counters are unrelated. This one is.
    #
    # P7C: stamped at the grab now, not here. `None` means the caller did not
    # supply one, which only happens off the capture path (the checks drive this
    # directly); the payload still carries whatever it was given rather than
    # minting a new index downstream.
    bus.emit("frame", frame_bgr,
             _source_frame_n if source_frame_n is None else source_frame_n)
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
