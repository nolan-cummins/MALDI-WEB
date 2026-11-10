#!/usr/bin/env python3
"""Pump orders: exactly one is sent per command (no retry, no added delay, so a
script's timing is what it says), and a rejected one is reported rather than
claimed. No hardware, no server.

Regression for a script  set_pressure 800 -> wait -> set_pressure 320  that left
the pump at 800 with nothing in the log saying why.
"""
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import pumps  # noqa: E402
from app.logging_bus import log_history  # noqa: E402
from app.scripts import ScriptEngine  # noqa: E402
from app.state import state  # noqa: E402

fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        fails.append(name)


def controller(behaviour):
    """A FluigentController whose SDK call follows `behaviour(call_no)`:
    'ok', 'err' (non-zero return) or 'raise'."""
    c = pumps.FluigentController()
    c.initialized, c.num_channels, c.setpoint_pressures = True, 2, [0.0, 0.0]
    calls = []

    def fake(idx, pressure):
        calls.append((idx, pressure, time.perf_counter()))
        what = behaviour(len(calls))
        if what == "raise":
            raise RuntimeError("busy")
        return 0 if what == "ok" else 7

    pumps.fgt_set_pressure = fake
    return c, calls


# ── the controller ──
c, calls = controller(lambda n: "ok")
check("accepted order is recorded", c.set_pressure(1, 800) is True and c.setpoint_pressures[1] == 800)

c, calls = controller(lambda n: "err" if n <= 2 else "ok")
check("a refused order is NOT retried", c.set_pressure(1, 320) is False and len(calls) == 1, len(calls))

c, calls = controller(lambda n: "raise")
check("an exception is NOT retried", c.set_pressure(1, 320) is False and len(calls) == 1, len(calls))

c, calls = controller(lambda n: "err")
c.setpoint_pressures[1] = 800.0
check("a refusal returns False", c.set_pressure(1, 320) is False)
check("...and the setpoint is NOT claimed", c.setpoint_pressures[1] == 800.0, c.setpoint_pressures)
check("...and it is logged as an error with the reason", any(
    "FAILED" in str(e) and "error 7" in str(e) for e in log_history(50)), log_history(3))

# ── the script engine ──
async def run(script):
    c, calls = controller(lambda n: "ok")
    eng = ScriptEngine(c, None)
    await eng.run(script)
    return calls


calls = asyncio.run(run([{"set_pressure": {"channel": 2, "pressure": 800}},
                         {"wait": 1},
                         {"set_pressure": {"channel": 2, "pressure": 320}}]))
check("the user's script sends both orders, in order", [(i, p) for i, p, _ in calls] == [(1, 800.0), (1, 320.0)], calls)
gap = calls[1][2] - calls[0][2]
check(f"no delay is added between orders (got {gap * 1000:.1f} ms for a 1 ms wait)", gap < 0.02, gap)

# A rejected order must not leave the UI claiming it took.
c, calls = controller(lambda n: "err")
state.last_error = ""
asyncio.run(ScriptEngine(c, None).run([{"set_pressure": {"channel": 2, "pressure": 320}}]))
check("a rejected order is surfaced as an error", "rejected" in state.last_error, state.last_error)

print("\nall checks passed" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
