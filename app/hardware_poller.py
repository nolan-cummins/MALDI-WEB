"""Dedicated hardware polling engine (100 Hz unless set in the Recording tab).

Decouples physical device telemetry (Fluigent pressure controller, Arduino stage)
from the camera frame rate and asyncio event loop.
Polls at >= 100 Hz regardless of whether the camera is at 30 fps, 565 fps,
paused, or dropping frames.
"""
from __future__ import annotations

import sys
import time
import threading
from typing import Callable, Any

from .state import get_current_source_frame_n

# On Windows, set multimedia timer resolution to 1 ms for sub-10ms sleep accuracy
_HAS_WINMM = False
if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.winmm.timeBeginPeriod(1)
        _HAS_WINMM = True
    except Exception:
        pass


class HardwarePoller:
    """Runs a dedicated background loop polling hardware at target_hz (default 100 Hz)."""

    def __init__(
        self,
        pump_getter: Callable[[], Any],
        stage_getter: Callable[[], Any],
        state: Any,
        state_lock: threading.Lock,
        watchdog: Any,
        logger_getter: Callable[[], Any],
        target_hz: float = 100.0,
    ):
        self._pump_getter = pump_getter
        self._stage_getter = stage_getter
        self._state = state
        self._lock = state_lock
        self._watchdog = watchdog
        self._logger_getter = logger_getter
        self._running = False
        self._thread: threading.Thread | None = None
        self._ticks = 0
        self.measured_hz = 0.0      # polls actually completed, over the last second
        self.set_rate(target_hz)

    MIN_HZ, MAX_HZ = 1.0, 1000.0

    def set_rate(self, hz: float) -> float:
        """Change the rate, live. Rows are only as fresh as the devices: the
        stage reports at its own firmware rate, a pump read can take longer
        than a fast tick (measured_hz then shows what was achieved)."""
        self.target_hz = min(self.MAX_HZ, max(self.MIN_HZ, float(hz)))
        self.dt = 1.0 / self.target_hz
        self._reanchor = True
        return self.target_hz

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._running = True
        self._thread = threading.Thread(target=self._poll_loop, name="hardware-poller-100hz", daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _poll_loop(self):
        start_time = time.perf_counter()
        tick = 0
        rate_t0, rate_n = start_time, 0
        while self._running:
            if self._reanchor:                   # a new rate: a new schedule
                self._reanchor = False
                start_time, tick = time.perf_counter(), 0
            tick += 1
            self._ticks = tick
            rate_n += 1
            now = time.perf_counter()
            if now - rate_t0 >= 1.0:
                self.measured_hz = rate_n / (now - rate_t0)
                rate_t0, rate_n = now, 0
            try:
                self._poll_once()
            except Exception as e:
                # Never let an unhandled device exception crash the poller loop
                try:
                    with self._lock:
                        self._state.last_error = f"hardware poller error: {e}"
                except Exception:
                    pass

            deadline = start_time + tick * self.dt
            delay = deadline - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            elif delay < -self.dt:
                # Slipped behind (e.g. OS sleep or lag); re-anchor schedule
                start_time = time.perf_counter()
                tick = 0

    def _poll_once(self):
        now_perf = time.perf_counter_ns()
        now_wall = round(time.time(), 6)
        src_frame = get_current_source_frame_n()

        pump = self._pump_getter()
        stage = self._stage_getter()

        # ── 1. Pumps ──────────────────────────────────────────────────────────
        p1 = p2 = None
        sp1 = sp2 = 0.0
        if pump is not None and getattr(pump, "initialized", False):
            try:
                if pump.num_channels > 0:
                    p1 = pump.get_pressure(0)
                if pump.num_channels > 1:
                    p2 = pump.get_pressure(1)
                if hasattr(pump, "setpoints") and len(pump.setpoints) >= 2:
                    sp1, sp2 = float(pump.setpoints[0]), float(pump.setpoints[1])
                elif hasattr(pump, "setpoint_pressures") and len(pump.setpoint_pressures) >= 2:
                    sp1, sp2 = float(pump.setpoint_pressures[0]), float(pump.setpoint_pressures[1])
            except Exception:
                pass
        else:
            with self._lock:
                if len(self._state.pump_pressures) > 0:
                    p1 = self._state.pump_pressures[0]
                if len(self._state.pump_pressures) > 1:
                    p2 = self._state.pump_pressures[1]
                if len(self._state.pump_setpoints) > 0:
                    sp1 = float(self._state.pump_setpoints[0] or 0.0)
                if len(self._state.pump_setpoints) > 1:
                    sp2 = float(self._state.pump_setpoints[1] or 0.0)

        # ── 2. Stage ──────────────────────────────────────────────────────────
        x = y = z = 0.0
        sx = sy = sz = 0.0
        settings = {}
        if stage is not None and getattr(stage, "is_connected", False):
            try:
                x, y, z = stage.get_position()
                sx, sy, sz = stage.get_setpoints()
                settings = getattr(stage, "settings", {}) or {}
            except Exception:
                pass
        else:
            with self._lock:
                x = float(self._state.stage_x or 0.0)
                y = float(self._state.stage_y or 0.0)
                z = float(self._state.stage_z or 0.0)
                sx = float(self._state.stage_desired_x or 0.0)
                sy = float(self._state.stage_desired_y or 0.0)
                sz = float(self._state.stage_desired_z or 0.0)
            if stage is not None:
                settings = getattr(stage, "settings", {}) or {}

        # ── 3. Update Shared AppState & Watchdog ───────────────────────────────
        with self._lock:
            while len(self._state.pump_pressures) < 2:
                self._state.pump_pressures.append(None)
            self._state.pump_pressures[0] = p1
            self._state.pump_pressures[1] = p2

            while len(self._state.pump_setpoints) < 2:
                self._state.pump_setpoints.append(0.0)
            # Setpoints and stage targets are written back only when they came
            # from the device. Without one they were read from this same state
            # a moment ago, outside the lock: writing them back would undo any
            # set_pressure or move commanded in between.
            if pump is not None and getattr(pump, "initialized", False):
                self._state.pump_setpoints[0] = sp1
                self._state.pump_setpoints[1] = sp2

            self._state.stage_x = x
            self._state.stage_y = y
            self._state.stage_z = z
            if stage is not None and getattr(stage, "is_connected", False):
                self._state.stage_desired_x = sx
                self._state.stage_desired_y = sy
                self._state.stage_desired_z = sz

        if self._watchdog:
            self._watchdog.heartbeat("pumps")
            self._watchdog.heartbeat("stage")
            with self._lock:
                self._state.watchdog = self._watchdog.as_dict()

        # ── 4. Telemetry Logging to DataLogger ────────────────────────────────
        datalogger = self._logger_getter()
        if datalogger is not None:
            cfg_x = settings.get("x", {}) or {}
            cfg_y = settings.get("y", {}) or {}
            cfg_z = settings.get("z", {}) or {}

            hw_record = {
                "perf_counter_ns": now_perf,
                "timestamp": now_wall,
                "source_frame": src_frame,
                "pump1_pressure": "" if p1 is None else round(float(p1), 3),
                "pump1_setpoint": round(float(sp1), 3),
                "pump2_pressure": "" if p2 is None else round(float(p2), 3),
                "pump2_setpoint": round(float(sp2), 3),
                "stage_x": x,
                "stage_x_accel": cfg_x.get("accel", ""),
                "stage_x_speed": cfg_x.get("speed", ""),
                "stage_x_stepsize": cfg_x.get("stepsize", ""),
                "stage_y": y,
                "stage_y_accel": cfg_y.get("accel", ""),
                "stage_y_speed": cfg_y.get("speed", ""),
                "stage_y_stepsize": cfg_y.get("stepsize", ""),
                "stage_z": z,
                "stage_z_accel": cfg_z.get("accel", ""),
                "stage_z_speed": cfg_z.get("speed", ""),
                "stage_z_stepsize": cfg_z.get("stepsize", ""),
            }
            datalogger.on_hardware(hw_record)
