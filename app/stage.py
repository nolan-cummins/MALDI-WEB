"""Stage controller: real Arduino (pyserial) or sim fallback.

The Arduino firmware (maldi.ino) broadcasts `P:X:Y:Z:...` telemetry constantly
(~4 Hz idle, ~30 Hz while moving). If the host never drains the RX side, the
firmware's Serial buffer fills and printPositionUpdates() blocks inside loop(),
which stops steppers[i]->run() AND stops incoming commands being read: the
stage locks up and never moves again. So a reader thread is not optional -- it
is what keeps the firmware's loop() alive.
"""
from __future__ import annotations

import threading
import time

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
        # The firmware's internal setpoints, kept in sync from P: telemetry.
        self.target_x = 0.0
        self.target_y = 0.0
        self.target_z = 0.0
        self.settings: dict = {"x": {"speed": 1000, "accel": 500, "stepsize": 100},
                               "y": {"speed": 1000, "accel": 500, "stepsize": 100},
                               "z": {"speed": 1000, "accel": 500, "stepsize": 100}}
        self._rx_thread: threading.Thread | None = None
        self._running = False
        self._pos_lock = threading.Lock()
        # axis -> (expected firmware setpoint, monotonic deadline); an expected
        # setpoint of None means "equal to the actual position" (after a stop).
        # See _parse_position.
        self._pending: dict[str, tuple[int | None, float]] = {}

    # How long a just-sent setpoint outranks telemetry that has not caught up.
    SETPOINT_GRACE_S = 0.5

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
            if any(kw in desc for kw in ("arduino", "ch340", "cp210", "ftdi",
                                         "usb serial device")) or vid == 0x2341:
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
                write_timeout=0.5,
            )
            # The desktop app asserted DTR explicitly; without it USB CDC
            # adapters can appear open while never passing data.
            self.ser.dtr = True
            self.ser.rts = False
            self.ser.reset_input_buffer()
            self.is_connected = True
            print(f"[Arduino] Connected on {self.port_name}")
            self._running = True
            self._rx_thread = threading.Thread(target=self._read_loop, daemon=True)
            self._rx_thread.start()
            time.sleep(2)
            self._send("S\n")
            time.sleep(0.1)
            # Make sure the firmware's fallback speed/accel are sane: a C:/A:
            # command without explicit values uses defaultSpeed/defaultAccel,
            # and starting at 0 means motors refuse to step at all.
            self._send("D:SPEED:1000\n")
            self._send("D:ACCEL:500\n")
            return True
        except Exception as e:
            print(f"[Arduino] connect error: {e}")
            self.is_connected = False
            return False

    def _read_loop(self):
        """Drain the Arduino's telemetry stream.

        Besides giving the UI real positions, this is what keeps the firmware
        responsive: the P: broadcasts fill the USB buffer, and a full buffer
        blocks the firmware's loop() -- motors stop, commands go unread.
        """
        failing = False
        while self._running and self.ser is not None:
            try:
                line = self.ser.readline()
            except Exception as e:
                # Keep draining after a transient error: the thread exiting would
                # leave the firmware to fill its TX buffer and lock up, exactly
                # what this loop exists to prevent. Log once per run of errors.
                if not self._running:
                    break
                if not failing:
                    print(f"[Arduino] read error: {e}")
                failing = True
                time.sleep(0.5)
                continue
            failing = False
            if not line:
                continue
            text = line.decode("utf-8", errors="ignore").strip()
            if text.startswith("P:"):
                self._parse_position(text)

    def _parse_position(self, text: str):
        # P:X:Y:Z:Xs:Ys:Zs:Xspd:Yspd:Zspd:Xacc:Yacc:Zacc:Timestamp
        parts = text.split(":")
        if len(parts) != 14:
            return
        try:
            x, y, z = int(parts[1]), int(parts[2]), int(parts[3])
            # parts[4..6] are the firmware's internal setpoints. They are the
            # authoritative "desired" state: the desktop app synced its UI from
            # them for exactly this reason. Without them a firmware stop (which
            # snaps setpoints to current position) left the UI's Setpoint field
            # showing a target the controller had already abandoned.
            xs, ys, zs = int(parts[4]), int(parts[5]), int(parts[6])
        except ValueError:
            return
        now = time.monotonic()
        with self._pos_lock:
            self.x, self.y, self.z = float(x), float(y), float(z)
            for axis, pos, sp in (("x", x, xs), ("y", y, ys), ("z", z, zs)):
                # A frame already in flight when we sent a move still carries the
                # OLD setpoint. Taking it would undo the move host-side, and the
                # next jog click would then step from the old target, so rapid
                # clicks (or a held W/A/S/D key) would lose steps. Hold the
                # commanded value until the firmware echoes it or the grace
                # period runs out (the firmware may have refused or clamped it).
                pending = self._pending.get(axis)
                if pending is not None:
                    expect = pos if pending[0] is None else pending[0]
                    if sp != expect and now < pending[1]:
                        continue
                    del self._pending[axis]
                setattr(self, f"target_{axis}", float(sp))

    def _expect(self, axis: str, setpoint: int | None):
        """Hold the host setpoint for `axis` until telemetry shows `setpoint`
        (None: setpoint == actual). Caller holds _pos_lock."""
        self._pending[axis] = (setpoint, time.monotonic() + self.SETPOINT_GRACE_S)

    def get_setpoints(self) -> tuple[float, float, float]:
        """The firmware's internal setpoints (its authoritative desired state)."""
        with self._pos_lock:
            return self.target_x, self.target_y, self.target_z

    def _send(self, cmd: str):
        if self.ser and self.is_connected:
            try:
                self.ser.write(cmd.encode("utf-8"))
                # Small writes sit in the OS buffer on Windows; without an
                # explicit flush the firmware may not see the command for a
                # long time.
                self.ser.flush()
            except Exception as e:
                print(f"[Arduino] send error: {e}")

    # The firmware labels its third axis 'A' (Protoneer shield A-axis), not 'Z'.
    _FW_AXIS = {"x": "X", "y": "Y", "z": "A"}

    def move_abs(self, axis: str, value: float):
        """Move ONE axis to an absolute setpoint.

        Uses the firmware's per-axis 'A:axis:sp:spd:acc' command rather than
        'C:x:y:z'. C: rewrites all three setpoints at once, and since our
        x/y/z mirror the live actual position from telemetry, sending C: while
        another axis was still in motion would command that axis to stop where
        it currently was. A: touches only the commanded axis and carries the
        axis's own speed/accel explicitly, so no firmware-default surprises.
        """
        # The firmware works in whole steps. Round (int() would truncate -0.6 to
        # 0) and keep the value actually sent as the target, so the host's
        # setpoint matches what the firmware will echo back.
        value = int(round(float(value)))
        s = self.settings.get(axis, {})
        speed = int(s.get("speed", 1000))
        accel = int(s.get("accel", 500))
        with self._pos_lock:
            setattr(self, f"target_{axis}", float(value))
            self._expect(axis, value)
        self._send(f"A:{self._FW_AXIS[axis]}:{value}:{speed}:{accel}\n")

    def move_rel(self, axis: str, delta: float):
        """Relative move is relative to the firmware's setpoint, not the actual.

        While an axis is gliding, actual trails setpoint; using actual as the
        base would pile up drift with every jog click.
        """
        with self._pos_lock:
            target = {"x": self.target_x, "y": self.target_y, "z": self.target_z}[axis] + float(delta)
        self.move_abs(axis, target)

    def get_position(self) -> tuple[float, float, float]:
        with self._pos_lock:
            return self.x, self.y, self.z

    def zero(self, axis=None):
        # Per-axis: command that axis to setpoint 0 (a move, not a re-origin).
        # Bare zero (Zero All) is the firmware's "Z", which re-origins all axes.
        # The firmware's Z handler zeroes ALL axes regardless of any axis token,
        # so the per-axis form must not use it.
        if axis in ("x", "y", "z"):
            self.move_abs(axis, 0.0)
        else:
            with self._pos_lock:
                self.target_x = self.target_y = self.target_z = 0.0
                for ax in ("x", "y", "z"):
                    self._expect(ax, 0)
            self._send("Z\n")

    def jog_start(self, axis: str, direction: str):
        """Start continuous jog using per-axis speed/accel settings."""
        s = self.settings.get(axis, {})
        speed = int(s.get("speed", 1000))
        accel = int(s.get("accel", 500))
        val = speed if direction == "+" else -speed
        self._send(f"A:{self._FW_AXIS[axis]}:{val}:{speed}:{accel}\n")

    def set_settings(self, axis: str, speed: float = None, accel: float = None, stepsize: float = None):
        """Update per-axis motion settings and push speed/accel to the firmware.

        The C: move command falls back to the firmware's defaultSpeed /
        defaultAccel when no explicit values are given, so any settings change
        must also update those defaults or the next move runs at stale speed.
        """
        s = self.settings.setdefault(axis, {"speed": 1000, "accel": 500, "stepsize": 100})
        if speed is not None:
            s["speed"] = max(1, int(speed))
        if accel is not None:
            s["accel"] = max(1, int(accel))
        if stepsize is not None:
            s["stepsize"] = max(1, float(stepsize))
        self._send(f"D:SPEED:{int(s['speed'])}\n")
        self._send(f"D:ACCEL:{int(s['accel'])}\n")

    def jog_stop(self, axis: str):
        """Halt motion.

        The firmware's stop is 'S' (copy current position into setpoints). The
        previous 'D:SPEED:0' did NOT stop anything -- it only changed the
        default speed, so every later C: move ran at speed 0 and the stage
        looked permanently dead until reboot.

        S halts EVERY axis; the firmware has no per-axis stop, so `axis` is
        ignored. The host setpoints snap to the actual position right away,
        as the firmware's do: otherwise a jog sent before the next P: frame
        would step from the target the stop just abandoned.
        """
        with self._pos_lock:
            self.target_x, self.target_y, self.target_z = self.x, self.y, self.z
            for ax in ("x", "y", "z"):
                self._expect(ax, None)
        self._send("S\n")

    def close(self):
        self._running = False
        if self.ser and self.is_connected:
            try:
                self.ser.close()
            except Exception:
                pass
            self.is_connected = False
            print(f"[Arduino] Closed {self.port_name}")


def create_stage_controller():
    """Return a connected Arduino controller, or None when hardware is absent."""
    ctrl = ArduinoController()
    return ctrl if ctrl.connect() else None
