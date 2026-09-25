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
    sim: bool = True
    recording: bool = False
    record_progress: float = 0.0
    fps: float = 0.0
    filter_timings_ms: float = 0.0
    frames_dropped: int = 0
    pump_pressures: list[float] = field(default_factory=lambda: [0.0, 0.0])
    pump_setpoints: list[float] = field(default_factory=lambda: [0.0, 0.0])
    stage_x: float = 0.0
    stage_y: float = 0.0
    stage_z: float = 0.0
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
        d = {
            "sim": self.sim,
            "recording": self.recording,
            "record_progress": self.record_progress,
            "fps": round(self.fps, 1),
            "filter_timings_ms": round(self.filter_timings_ms, 1),
            "frames_dropped": self.frames_dropped,
            "pump_pressures": [round(p, 2) for p in self.pump_pressures],
            "pump_setpoints": [round(p, 1) for p in self.pump_setpoints],
            "stage": {"x": round(self.stage_x, 2), "y": round(self.stage_y, 2), "z": round(self.stage_z, 2)},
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

# Frame broadcast: asyncio queues per registered WS client
_frame_queues: list = []
_frame_queues_lock = threading.Lock()

def register_frame_queue(q):
    with _frame_queues_lock:
        _frame_queues.append(q)

def unregister_frame_queue(q):
    with _frame_queues_lock:
        if q in _frame_queues:
            _frame_queues.remove(q)

# Latest frame cache (for screenshot / recording / trackers)
_latest_frame = None
_latest_frame_lock = threading.Lock()

def get_latest_frame():
    """Return a copy of the most recent broadcast frame, or None."""
    with _latest_frame_lock:
        return None if _latest_frame is None else _latest_frame.copy()

def update_latest_frame(frame_bgr):
    global _latest_frame
    with _latest_frame_lock:
        _latest_frame = frame_bgr.copy() if frame_bgr is not None else None
    if frame_bgr is not None:
        state.frame_w, state.frame_h = frame_bgr.shape[1], frame_bgr.shape[0]

def broadcast_frame(frame_bgr):
    """Push frame JPEG to all registered WS client queues. Drop if queue full."""
    import cv2
    update_latest_frame(frame_bgr)
    bus.emit("frame", frame_bgr)
    if frame_bgr.dtype == np.uint16:
        display = (frame_bgr >> 8).astype(np.uint8)  # MSB-aligned 12-bit >>8 (Qt parity)
    else:
        display = frame_bgr
    h, w = display.shape[:2]
    scale = min(960 / w, 600 / h, 1.0)
    if scale < 1.0:
        new_w, new_h = int(w * scale), int(h * scale)
        display = cv2.resize(display, (new_w, new_h), interpolation=cv2.INTER_NEAREST)
    else:
        display = frame_bgr
    ret, jpg = cv2.imencode('.jpg', display, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
    if not ret:
        return
    jpg_bytes = jpg.tobytes()
    with _frame_queues_lock:
        for q in _frame_queues[:]:
            try:
                q.put_nowait(jpg_bytes)
            except:
                pass  # drop frame if queue full