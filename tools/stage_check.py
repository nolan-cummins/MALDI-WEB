"""Self-check for app.stage.ArduinoController against a fake serial port.

Run: .venv/Scripts/python.exe tools/stage_check.py
The real COM port is held by the server, so this drives the controller through
a stub serial object and asserts the protocol behaviour the firmware expects.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.stage import ArduinoController


class FakeSerial:
    def __init__(self):
        self.written = []           # every byte string passed to write()
        self.rx = b""               # bytes the "firmware" would deliver
        self.dtr = None

    def write(self, data):
        self.written.append(data.decode())
        # Firmware echoes a P: frame after each command, like the real one does
        # within 250 ms of any state change.
        self.rx += b"P:100:200:300:100:200:300:0:0:0:500:500:500:42\r\n"

    def readline(self):
        if not self.rx:
            return b""
        line, _, self.rx = self.rx.partition(b"\n")
        return line + b"\n" if line else b""

    def flush(self): pass
    def reset_input_buffer(self): pass


def main():
    c = ArduinoController()
    c.ser = FakeSerial()
    c.is_connected = True

    # move_abs targets ONE axis via the firmware's A: command (the third axis is
    # labelled 'A' on the Protoneer shield), carrying speed/accel explicitly.
    c.move_abs("z", -700.0)
    assert c.ser.written[-1] == "A:A:-700:1000:500\n", c.ser.written[-1]

    # telemetry parse: actual positions AND the firmware's setpoints
    c._parse_position("P:100:200:300:100:200:300:0:0:0:500:500:500:42")
    assert c.get_position() == (100.0, 200.0, 300.0), c.get_position()
    assert c.get_setpoints() == (100.0, 200.0, 300.0), c.get_setpoints()

    # move_rel is relative to the firmware's setpoint, not the trailing actual
    c.move_rel("x", 50.0)
    assert c.ser.written[-1] == "A:X:150:1000:500\n", c.ser.written[-1]

    # stop sends the firmware stop, never D:SPEED:0 (which zeroed defaultSpeed
    # and made every later move run at speed 0)
    c.jog_stop("z")
    assert c.ser.written[-1] == "S\n", c.ser.written[-1]

    # settings push the firmware defaults that C:/A: fall back to
    c.set_settings("z", speed=1200, accel=600, stepsize=100)
    assert "D:SPEED:1200\n" in c.ser.written and "D:ACCEL:600\n" in c.ser.written

    # per-axis zero commands a 0 setpoint (a move), NOT the firmware Z -- its Z
    # handler zeroes all axes regardless of any axis token. Bare zero is Zero All.
    c.zero("z")
    assert c.ser.written[-1] == "A:A:0:1200:600\n", c.ser.written[-1]
    c.zero("x")
    assert c.ser.written[-1] == "A:X:0:1000:500\n", c.ser.written[-1]
    c.zero(None)
    assert c.ser.written[-1] == "Z\n", c.ser.written[-1]

    print("ok: stage protocol check passed (10 asserts)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
