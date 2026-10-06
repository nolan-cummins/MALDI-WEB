#!/usr/bin/env python3
"""Pump orders: a rejected order is retried and reported, and two orders to one
channel are spaced out. No hardware, no server.

Regression for a script  set_pressure 800 -> wait 1 (ms!) -> set_pressure 320
that left the pump at 800: the second order, 4 ms after the first, was lost and
nothing said so.
"""
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import pumps  # noqa: E402
from app.logging_bus import log_history  # noqa: E402
from app.scripts import PRESSURE_MIN_GAP_S, ScriptEngine  # noqa: E402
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
check("an order refused twice is retried and lands", c.set_pressure(1, 320) is True and len(calls) == 3
      and c.setpoint_pressures[1] == 320, (len(calls), c.setpoint_pressures))

c, calls = controller(lambda n: "raise" if n == 1 else "ok")
check("an exception is retried", c.set_pressure(1, 320) is True and len(calls) == 2)

c, calls = controller(lambda n: "err")
c.setpoint_pressures[1] = 800.0
check("a persistent refusal returns False", c.set_pressure(1, 320) is False and len(calls) == c.SET_TRIES)
check("...and the setpoint is NOT claimed", c.setpoint_pressures[1] == 800.0, c.setpoint_pressures)
check("...and it is logged as an error", any("FAILED" in (e.get("message") or e.get("msg") or str(e))
                                              for e in log_history(50)), log_history(5))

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
check(f"same-channel orders are spaced >= {PRESSURE_MIN_GAP_S * 1000:.0f} ms (got {gap * 1000:.0f})",
      gap >= PRESSURE_MIN_GAP_S - 0.002, gap)

calls = asyncio.run(run([{"set_pressure": {"channel": 1, "pressure": 100}},
                         {"set_pressure": {"channel": 2, "pressure": 200}}]))
check("different channels are not delayed", calls[1][2] - calls[0][2] < PRESSURE_MIN_GAP_S, calls)

# A rejected order must not leave the UI claiming it took.
c, calls = controller(lambda n: "err")
state.last_error = ""
asyncio.run(ScriptEngine(c, None).run([{"set_pressure": {"channel": 2, "pressure": 320}}]))
check("a rejected order is surfaced as an error", "rejected" in state.last_error, state.last_error)

print("\nall checks passed" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
