"""Self-check for app.stage.ArduinoController against a fake serial port.

Run: .venv/Scripts/python.exe tools/stage_check.py
The real COM port is held by the server, so this drives the controller through
a stub serial object and asserts the protocol behaviour the firmware expects.
"""
import asyncio
import sys
import threading
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.stage import ArduinoController

fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        fails.append(name)


def frame(x, y, z, xs, ys, zs):
    """A firmware P: telemetry line: actual positions, then setpoints."""
    return f"P:{x}:{y}:{z}:{xs}:{ys}:{zs}:0:0:0:500:500:500:42"


class FakeSerial:
    def __init__(self):
        self.written = []           # every byte string passed to write()
        self.rx = []                # lines (or exceptions) readline() returns in turn
        self.dtr = None

    def write(self, data):
        self.written.append(data.decode())

    def readline(self):
        if not self.rx:
            time.sleep(0.01)
            return b""
        item = self.rx.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def flush(self): pass
    def reset_input_buffer(self): pass
    def close(self): pass


def controller():
    c = ArduinoController()
    c.ser = FakeSerial()
    c.is_connected = True
    return c


def protocol():
    c = controller()

    # telemetry parse: actual positions AND the firmware's setpoints
    c._parse_position(frame(100, 200, 300, 100, 200, 300))
    check("telemetry: actual positions parsed", c.get_position() == (100.0, 200.0, 300.0), c.get_position())
    check("telemetry: firmware setpoints parsed", c.get_setpoints() == (100.0, 200.0, 300.0), c.get_setpoints())

    # move_abs targets ONE axis via the firmware's A: command (the third axis is
    # labelled 'A' on the Protoneer shield), carrying speed/accel explicitly.
    c.move_abs("z", -700.0)
    check("move_abs z sends A:A", c.ser.written[-1] == "A:A:-700:1000:500\n", c.ser.written[-1])

    # move_rel is relative to the firmware's setpoint, not the trailing actual
    c.move_rel("x", 50.0)
    check("move_rel steps from the setpoint", c.ser.written[-1] == "A:X:150:1000:500\n", c.ser.written[-1])

    # stop sends the firmware stop, never D:SPEED:0 (which zeroed defaultSpeed
    # and made every later move run at speed 0)
    c.jog_stop("z")
    check("stop sends S", c.ser.written[-1] == "S\n", c.ser.written[-1])
    check("stop never sends D:SPEED:0", "D:SPEED:0\n" not in c.ser.written)

    # settings push the firmware defaults that C:/A: fall back to
    c.set_settings("z", speed=1200, accel=600, stepsize=100)
    check("settings push firmware defaults",
          "D:SPEED:1200\n" in c.ser.written and "D:ACCEL:600\n" in c.ser.written, c.ser.written[-2:])

    # per-axis zero commands a 0 setpoint (a move), NOT the firmware Z -- its Z
    # handler zeroes all axes regardless of any axis token. Bare zero is Zero All.
    c.zero("z")
    check("zero z is a move with z's settings", c.ser.written[-1] == "A:A:0:1200:600\n", c.ser.written[-1])
    c.zero("x")
    check("zero x is a move", c.ser.written[-1] == "A:X:0:1000:500\n", c.ser.written[-1])
    c.zero(None)
    check("zero all sends Z", c.ser.written[-1] == "Z\n", c.ser.written[-1])

    # jog_start uses the firmware axis letters too ('Z' is not an axis to it)
    c.jog_start("z", "+")
    check("jog_start z sends A:A", c.ser.written[-1].startswith("A:A:"), c.ser.written[-1])

    # whole steps: round, do not truncate, and keep what was sent as the target
    c = controller()
    c.move_abs("x", -0.6)
    check("move_abs rounds (-0.6 -> -1)", c.ser.written[-1] == "A:X:-1:1000:500\n", c.ser.written[-1])
    check("target is the value sent", c.get_setpoints()[0] == -1.0, c.get_setpoints())


def stale_frames():
    """Telemetry that was already in flight when a command went out carries the
    OLD setpoint; it must not undo the command host-side."""
    c = controller()
    c._parse_position(frame(0, 0, 0, 0, 0, 0))
    for _ in range(3):                       # a held jog key: click, stale frame, click ...
        c.move_rel("x", 50.0)
        c._parse_position(frame(0, 0, 0, 0, 0, 0))
    check("jog clicks between stale frames accumulate (3 x 50 = 150)",
          c.ser.written[-1] == "A:X:150:1000:500\n" and c.get_setpoints()[0] == 150.0,
          (c.ser.written[-1], c.get_setpoints()))
    check("other axes still follow telemetry while x is held",
          (c._parse_position(frame(0, 7, 0, 0, 7, 0)) or c.get_setpoints()[1]) == 7.0, c.get_setpoints())

    c._parse_position(frame(10, 0, 0, 150, 0, 0))          # firmware echoes the target
    check("an echo releases the hold", "x" not in c._pending, c._pending)
    c._parse_position(frame(120, 0, 0, 120, 0, 0))         # e.g. firmware stopped itself
    check("after the echo, telemetry is authoritative again", c.get_setpoints()[0] == 120.0, c.get_setpoints())

    # a firmware that clamps or refuses: telemetry wins once the grace runs out
    c.SETPOINT_GRACE_S = 0.05
    c.move_abs("y", 5000)
    c._parse_position(frame(120, 0, 0, 120, 4000, 0))
    check("a clamped setpoint is held within the grace period", c.get_setpoints()[1] == 5000.0, c.get_setpoints())
    time.sleep(0.06)
    c._parse_position(frame(120, 0, 0, 120, 4000, 0))
    check("...and accepted after it", c.get_setpoints()[1] == 4000.0, c.get_setpoints())

    # stop: setpoints snap to the actual position immediately, and a stale frame
    # carrying the abandoned target does not bring it back
    c = controller()
    c._parse_position(frame(300, 0, 0, 1000, 0, 0))       # x gliding toward 1000
    c.jog_stop("x")
    check("stop snaps the setpoint to the actual position", c.get_setpoints()[0] == 300.0, c.get_setpoints())
    c._parse_position(frame(310, 0, 0, 1000, 0, 0))       # in flight before the stop
    check("a stale frame does not restore the abandoned target", c.get_setpoints()[0] == 300.0, c.get_setpoints())
    c.move_rel("x", 10.0)
    check("a jog right after stop steps from where it stopped",
          c.ser.written[-1] == "A:X:310:1000:500\n", c.ser.written[-1])
    c = controller()
    c._parse_position(frame(300, 0, 0, 1000, 0, 0))
    c.jog_stop(None)
    c._parse_position(frame(312, 0, 0, 312, 0, 0))        # the stop's own frame
    check("the stop's frame is accepted", c.get_setpoints()[0] == 312.0 and not c._pending, c.get_setpoints())

    # zero all: a stale frame does not restore the pre-zero setpoints
    c = controller()
    c._parse_position(frame(300, 400, 500, 300, 400, 500))
    c.zero(None)
    c._parse_position(frame(300, 400, 500, 300, 400, 500))
    check("zero all is not undone by a stale frame", c.get_setpoints() == (0.0, 0.0, 0.0), c.get_setpoints())


def malformed():
    c = controller()
    c._parse_position(frame(1, 2, 3, 1, 2, 3))
    for bad in ("P:100:2", "P:a:b:c:d:e:f:0:0:0:0:0:0:0", "P:" + ":".join(["1"] * 20), ""):
        c._parse_position(bad)
    check("partial / garbled lines are ignored", c.get_position() == (1.0, 2.0, 3.0), c.get_position())


def reader():
    """The reader keeps draining after a transient serial error: if it exited,
    the firmware's TX buffer would fill and its loop() would lock up."""
    c = controller()
    c.ser.rx = [OSError("transient"), (frame(5, 6, 7, 5, 6, 7) + "\r\n").encode(), b"junk\n"]
    c._running = True
    t = threading.Thread(target=c._read_loop, daemon=True)
    t.start()
    deadline = time.time() + 3
    while c.get_position() != (5.0, 6.0, 7.0) and time.time() < deadline:
        time.sleep(0.02)
    check("reader survives a serial error and keeps parsing", c.get_position() == (5.0, 6.0, 7.0), c.get_position())
    c.close()
    t.join(2)
    check("close() ends the reader", not t.is_alive())


def endpoints():
    """The HTTP layer: one S per Stop, and desired comes from the firmware."""
    from app import main
    c = controller()
    c._parse_position(frame(1, 2, 3, 4, 5, 6))
    saved = main._stage
    main._stage = c
    try:
        r = asyncio.run(main.stage_stop(axis=None))
        check("Stop all sends one S, not three", c.ser.written.count("S\n") == 1, c.ser.written)
        r = asyncio.run(main.stage_stop(axis="x"))
        check("a single-axis Stop reports that every axis stopped", r["stopped"] == ["x", "y", "z"], r)
        c = controller()
        c._parse_position(frame(1, 2, 3, 4, 5, 6))
        main._stage = c
        r = asyncio.run(main.get_stage())
        check("GET /api/stage desired is the firmware setpoints",
              r["desired"] == {"x": 4.0, "y": 5.0, "z": 6.0} and (r["x"], r["y"], r["z"]) == (1.0, 2.0, 3.0), r)
    finally:
        main._stage = saved


def main_():
    protocol()
    stale_frames()
    malformed()
    reader()
    endpoints()
    print()
    print("FAILED: " + ", ".join(fails) if fails else "all stage checks passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main_())
