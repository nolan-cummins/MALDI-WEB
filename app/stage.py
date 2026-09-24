"""Stage controller: real Arduino (pyserial) or sim fallback."""
from __future__ import annotations

# pyserial is optional
try:
    import serial
    import serial.tools.list_ports
    _HAVE_SERIAL = True
except ImportError:
    _HAVE_SERIAL = False


class ArduinoController:
    """Real Arduino stage via pyserial."""

    def __init__(self):
        self.ser: serial.Serial | None = None
        self.is_connected = False
        self.port_name: str = ""
        self.x = 0.0
        self.y = 0.0
        self.z = 0.0
        self.settings: dict = {"x": {"speed": 1000, "accel": 500, "stepsize": 100},
                               "y": {"speed": 1000, "accel": 500, "stepsize": 100},
                               "z": {"speed": 1000, "accel": 500, "stepsize": 100}}

    def _list_ports(self):
        if not _HAVE_SERIAL:
            return []
        try:
            return list(serial.tools.list_ports.comports())
        except Exception:
            return []

    def connect(self) -> bool:
        if not _HAVE_SERIAL:
            print("[Arduino] pyserial not available")
            return False

        ports = self._list_ports()
        for port in ports:
            desc = (port.description or "").lower()
            vid = port.vid
            pid = port.pid
            if any(kw in desc for kw in ("arduino", "ch340", "cp210", "ftdi")) or vid == 0x2341:
                self.port_name = port.device
                break
        if not self.port_name:
            print("[Arduino] No Arduino found")
            return False

        try:
            self.ser = serial.Serial(
                port=self.port_name,
                baudrate=115200,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=0.5,
            )
            self.is_connected = True
            print(f"[Arduino] Connected on {self.port_name}")
            import time
            time.sleep(2)
            self._send("S\n")
            time.sleep(0.1)
            self._send("L\n")
            return True
        except Exception as e:
            print(f"[Arduino] connect error: {e}")
            self.is_connected = False
            return False

    def _send(self, cmd: str):
        if self.ser and self.is_connected:
            try:
                self.ser.write(cmd.encode("utf-8"))
            except Exception as e:
                print(f"[Arduino] send error: {e}")

    def move_abs(self, axis: str, value: float):
        setattr(self, axis, float(value))
        self._send(f"C:{int(self.x)}:{int(self.y)}:{int(self.z)}\n")

    def move_rel(self, axis: str, delta: float):
        cur = getattr(self, axis, 0.0)
        self.move_abs(axis, cur + delta)

    def get_position(self) -> tuple[float, float, float]:
        return self.x, self.y, self.z

    def zero(self, axis=None):
        if axis in ("x", "y", "z"):
            setattr(self, axis, 0.0)
            self._send(f"Z:{axis.upper()}\n")
        else:
            self.x = self.y = self.z = 0.0
            self._send("Z\n")

    def jog_start(self, axis: str, direction: str):
        """Start continuous jog using per-axis speed/accel settings."""
        s = self.settings.get(axis, {})
        speed = int(s.get("speed", 1000))
        accel = int(s.get("accel", 500))
        val = speed if direction == "+" else -speed
        self._send(f"A:{axis.upper()}:{val}:{speed}:{accel}\n")

    def set_settings(self, axis: str, speed: float = None, accel: float = None, stepsize: float = None):
        """Update per-axis motion settings (speed/accel in µm/s counts, stepsize µm)."""
        s = self.settings.setdefault(axis, {"speed": 1000, "accel": 500, "stepsize": 100})
        if speed is not None:
            s["speed"] = max(1, int(speed))
        if accel is not None:
            s["accel"] = max(1, int(accel))
        if stepsize is not None:
            s["stepsize"] = max(1, float(stepsize))

    def jog_stop(self, axis: str):
        self._send(f"D:SPEED:0\n")

    def close(self):
        if self.ser and self.is_connected:
            try:
                self.ser.close()
            except Exception:
                pass
            self.is_connected = False
            print(f"[Arduino] Closed {self.port_name}")


def create_stage_controller(sim: bool):
    """Factory: return SimStage or real ArduinoController (with sim fallback)."""
    from .sim import SimStage

    if sim:
        return SimStage()

    ctrl = ArduinoController()
    if ctrl.connect():
        return ctrl

    print("[stage] Falling back to SimStage")
    return SimStage()
