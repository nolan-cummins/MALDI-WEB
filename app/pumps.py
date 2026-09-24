"""Pressure controller abstraction: real Fluigent or sim fallback."""
from __future__ import annotations
import time, threading
from pathlib import Path

# Fluigent SDK is OPTIONAL DEPENDENCY, VENDORED, not pip-installable:
# the upstream package is Python 2 and broken on PyPI. We always use the
# py3-fixed copy bundled at <repo>/tools/Fluigent (incl. its platform DLLs).
# `sys.path.insert(0, ...)` puts the vendored copy AHEAD of any installed
# `Fluigent` — never fall back to a pip-installed one.
_VENDOR_TOOLS = Path(__file__).resolve().parent.parent / "tools"
import sys
if str(_VENDOR_TOOLS) not in sys.path:
    sys.path.insert(0, str(_VENDOR_TOOLS))

try:
    from Fluigent.SDK import (
        fgt_detect, fgt_init, fgt_close,
        fgt_calibratePressure, fgt_get_pressureChannelCount, fgt_get_pressureStatus,
        fgt_set_pressure, fgt_get_pressure, fgt_get_pressureRange,
    )
    _HAVE_FLUIGENT = True
except ImportError:
    _HAVE_FLUIGENT = False


class FluigentController:
    """Real Fluigent hardware via SDK."""

    def __init__(self):
        self.initialized = False
        self.num_channels = 0
        self.calibrating: list[bool] = []
        self.setpoint_pressures: list[float] = []
        self._sn: list[str] = []

    def detect(self) -> bool:
        if not _HAVE_FLUIGENT:
            return False
        try:
            sns, _ = fgt_detect()
            if sns:
                self._sn = sns
                return True
        except Exception as e:
            print(f"[Fluigent] detect error: {e}")
        return False

    def initialize(self):
        if not self._sn:
            print("[Fluigent] No controllers detected")
            return
        try:
            fgt_init(self._sn)
            self.initialized = True
            self.num_channels = int(fgt_get_pressureChannelCount())
            self.calibrating = [False] * self.num_channels
            self.setpoint_pressures = [0.0] * self.num_channels
            print(f"[Fluigent] initialized: {self.num_channels} channel(s)")
        except Exception as e:
            print(f"[Fluigent] init error: {e}")
            self.initialized = False

    def set_pressure(self, idx: int, pressure: float):
        if not self.initialized:
            return
        try:
            fgt_set_pressure(idx, pressure)
            self.setpoint_pressures[idx] = pressure
        except Exception as e:
            print(f"[Fluigent] set_pressure error: {e}")

    def get_pressure(self, idx: int) -> float:
        if not self.initialized:
            return 0.0
        try:
            import logging
            logging.disable(logging.CRITICAL)
            error, pressure = fgt_get_pressure(idx, get_error=True)
            if hasattr(error, 'Calibrating') and error == error.Calibrating:
                self.calibrating[idx] = True
                return 0.0
            self.calibrating[idx] = False
            return pressure
        except Exception:
            return 0.0

    def get_range(self, idx: int) -> tuple[float, float]:
        if not self.initialized:
            return (0.0, 1000.0)
        try:
            return fgt_get_pressureRange(idx)
        except Exception:
            return (0.0, 1000.0)

    def calibrate(self, idx: int):
        if not self.initialized:
            return
        try:
            fgt_calibratePressure(idx)
        except Exception as e:
            print(f"[Fluigent] calibrate error: {e}")

    def zero(self, idx: int):
        self.set_pressure(idx, 0.0)

    def close(self):
        if self.initialized:
            try:
                fgt_close()
            except Exception:
                pass
            self.initialized = False


def create_pump_controller(sim: bool):
    """Factory: return SimPump or real FluigentController (with sim fallback)."""
    from .sim import SimPump

    if sim:
        return SimPump(num_channels=2)

    ctrl = FluigentController()
    if ctrl.detect():
        try:
            ctrl.initialize()
            return ctrl
        except Exception as e:
            print(f"[pumps] Fluigent init failed: {e}")
    print("[pumps] Falling back to SimPump")
    return SimPump(num_channels=2)
