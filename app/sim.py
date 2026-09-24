"""Simulation mode: fake camera, pump, stage for testing."""
from __future__ import annotations
import time, math, random, threading
import numpy as np
import cv2
from .state import state, state_lock, broadcast_frame, bus
from .filters import ingest_frame

random.seed(42)
np.random.seed(42)


class SimCamera(threading.Thread):
    """Generates synthetic frames: oscillating gradient + noise."""
    def __init__(self, fps=60, width=1936, height=1216, bit_depth=8):
        super().__init__(daemon=True)
        self.fps = fps
        self.width = width
        self.height = height
        self.bit_depth = bit_depth
        self.running = False
        self._stop_evt = threading.Event()
        self.frame_id = 0
        self._t0 = 0.0

    def run(self):
        if self._stop_evt.is_set():
            return
        self.running = True
        self._t0 = time.perf_counter()
        while self.running and not self._stop_evt.is_set():
            t = time.perf_counter() - self._t0
            frame = self._render(t)
            ingest_frame(frame)
            self.frame_id += 1
            with state_lock:
                state.fps = self.fps
                state.devices.camera = "streaming"
            broadcast_frame(frame)
            time.sleep(1.0 / self.fps)

    def set_settings(self, exposure=None, gain=None, width=None, height=None, fps=None, bit_depth=None):
        """Apply camera settings (sim: exposure/gain scale brightness)."""
        if exposure is not None:
            self._exposure_scale = min(2.0, max(0.1, exposure / 20.0))
        if gain is not None:
            self._gain_offset = min(80.0, max(0.0, gain / 10.0))
        if width is not None and int(width) > 0:
            self.width = int(width)
        if height is not None and int(height) > 0:
            self.height = int(height)
        if fps is not None and int(fps) > 0:
            self.fps = int(fps)
        if bit_depth in (8, 12):
            self.bit_depth = bit_depth

    def _render(self, t):
        w, h = self.width, self.height
        x = np.linspace(0, 1, w, dtype=np.float32)
        y = np.linspace(0, 1, h, dtype=np.float32)
        xx, yy = np.meshgrid(x, y)
        phase = math.sin(t * 0.5) * 0.5 + 0.5
        val = (xx * 0.6 + yy * 0.4) * 155 + phase * 40
        val = val * getattr(self, "_exposure_scale", 1.0) + getattr(self, "_gain_offset", 0.0)
        noise = np.random.normal(0, 8, (h, w)).astype(np.float32)
        val = np.clip(val + noise, 0, 255).astype(np.uint8)
        if self.bit_depth == 12:
            # simulate 12-bit MSB-aligned Mono16 (same convention as pylon's
            # ImageFormatConverter): value in top bits, low byte = sensor noise
            val16 = (val.astype(np.uint16) << 8) | np.random.randint(0, 256, (h, w), dtype=np.uint16)
            frame = cv2.cvtColor(val16, cv2.COLOR_GRAY2BGR)
        else:
            frame = cv2.cvtColor(val, cv2.COLOR_GRAY2BGR)
        cv2.putText(frame, f"SIM {t:.2f}s", (30, 50),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0, 200, 255), 2)
        return frame

    def stop(self):
        self.running = False
        self._stop_evt.set()


class SimPump:
    """Fake pressure controller with lag + noise."""
    def __init__(self, num_channels=2):
        self.num_channels = num_channels
        self.pressures = [0.0] * num_channels
        self.setpoints = [0.0] * num_channels

    def set_pressure(self, idx, value):
        self.setpoints[idx] = value

    def get_pressure(self, idx):
        target = self.setpoints[idx]
        cur = self.pressures[idx]
        diff = target - cur
        step = diff * 0.1 + random.uniform(-1, 1)
        self.pressures[idx] = cur + step
        return self.pressures[idx]

    def get_range(self, idx):
        return (0, 1000)

    def calibrate(self, idx):
        pass

    def zero(self, idx):
        self.setpoints[idx] = 0

    def initialize(self):
        pass


class SimStage:
    """Fake XYZ stage."""
    def __init__(self):
        self.x = 0.0
        self.y = 0.0
        self.z = 0.0
        self.settings: dict = {"x": {"speed": 1000, "accel": 500, "stepsize": 100},
                               "y": {"speed": 1000, "accel": 500, "stepsize": 100},
                               "z": {"speed": 1000, "accel": 500, "stepsize": 100}}

    def set_settings(self, axis: str, speed: float = None, accel: float = None, stepsize: float = None):
        s = self.settings.setdefault(axis, {"speed": 1000, "accel": 500, "stepsize": 100})
        if speed is not None:
            s["speed"] = max(1, int(speed))
        if accel is not None:
            s["accel"] = max(1, int(accel))
        if stepsize is not None:
            s["stepsize"] = max(1, float(stepsize))

    def move_abs(self, axis, val):
        setattr(self, axis, val)

    def move_rel(self, axis, delta):
        cur = getattr(self, axis)
        setattr(self, axis, cur + delta)

    def get_position(self):
        return self.x, self.y, self.z

    def zero(self, axis=None):
        if axis in ("x", "y", "z"):
            setattr(self, axis, 0.0)
        else:
            self.x = self.y = self.z = 0.0

    def jog_start(self, axis, direction):
        pass

    def jog_stop(self, axis):
        pass