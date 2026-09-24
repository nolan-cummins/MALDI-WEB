"""Device Watchdog - health monitoring (Qt-free, threading-based)."""
from __future__ import annotations
import time, threading, traceback
from enum import Enum
from dataclasses import dataclass, field


class DeviceState(Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNRESPONSIVE = "unresponsive"
    FAILED = "failed"
    RECOVERING = "recovering"


@dataclass
class DeviceHealth:
    name: str
    state: DeviceState = DeviceState.HEALTHY
    last_heartbeat: float = 0.0
    missed_heartbeats: int = 0
    error_count: int = 0
    last_error: str = ""
    expected_hz: float = 30.0
    on_state_change: object = None  # callback(name, state, message)


class DeviceWatchdog:
    """Monitors device heartbeats and error counts on a background thread."""

    HEARTBEAT_TIMEOUT_MS = 2000
    MAX_MISSED_HEARTBEATS = 3
    MAX_ERRORS_BEFORE_FAILED = 5

    def __init__(self):
        self._devices: dict[str, DeviceHealth] = {}
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.running = False

    def register_device(self, name: str, expected_hz: float = 30.0,
                        on_state_change=None):
        with self._lock:
            self._devices[name] = DeviceHealth(
                name=name, expected_hz=expected_hz, on_state_change=on_state_change)

    def devices(self) -> dict[str, DeviceHealth]:
        return self._devices

    def heartbeat(self, name: str):
        with self._lock:
            dev = self._devices.get(name)
            if dev is None:
                return
            dev.last_heartbeat = time.perf_counter()
            dev.missed_heartbeats = 0
            transition = (dev.state in (DeviceState.DEGRADED, DeviceState.UNRESPONSIVE))
            if transition:
                dev.state = DeviceState.HEALTHY
        if transition:
            self._notify(name, DeviceState.HEALTHY, "Heartbeat restored")

    def report_error(self, name: str, error: str):
        with self._lock:
            dev = self._devices.get(name)
            if dev is None:
                return
            dev.error_count += 1
            dev.last_error = error
            exceeded = dev.error_count >= self.MAX_ERRORS_BEFORE_FAILED
            if exceeded:
                dev.state = DeviceState.FAILED
        if exceeded:
            self._notify(name, DeviceState.FAILED, f"Error threshold exceeded: {error}")

    def start_monitoring(self):
        if self.running:
            return
        self.running = True
        self._thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._thread.start()

    def stop_monitoring(self):
        self.running = False

    def _monitor_loop(self):
        while self.running:
            now = time.perf_counter()
            transitions = []
            with self._lock:
                for name, dev in self._devices.items():
                    timeout_ms = max(self.HEARTBEAT_TIMEOUT_MS, (1000.0 / dev.expected_hz) * 3)
                    elapsed_ms = (now - dev.last_heartbeat) * 1000 if dev.last_heartbeat else float("inf")
                    if dev.state == DeviceState.HEALTHY:
                        if elapsed_ms > timeout_ms:
                            dev.missed_heartbeats += 1
                            if dev.missed_heartbeats >= self.MAX_MISSED_HEARTBEATS:
                                dev.state = DeviceState.DEGRADED
                                transitions.append((name, DeviceState.DEGRADED,
                                                    f"Missed {dev.missed_heartbeats} heartbeats"))
                    elif dev.state == DeviceState.DEGRADED:
                        if elapsed_ms > timeout_ms * 2:
                            dev.state = DeviceState.UNRESPONSIVE
                            transitions.append((name, DeviceState.UNRESPONSIVE, "No response to probes"))
            for name, st, msg in transitions:
                self._notify(name, st, msg)
            time.sleep(0.5)

    def _notify(self, name: str, new_state: DeviceState, message: str):
        dev = self._devices.get(name)
        cb = dev.on_state_change if dev else None
        if cb:
            try:
                cb(name, new_state, message)
            except Exception:
                traceback.print_exc()

    def as_dict(self) -> dict:
        with self._lock:
            return {name: {
                "state": dev.state.value,
                "missed_heartbeats": dev.missed_heartbeats,
                "error_count": dev.error_count,
                "last_error": dev.last_error,
            } for name, dev in self._devices.items()}