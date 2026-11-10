#!/usr/bin/env python3
"""Startup is safe by default, offline (no server).

* A saved startup default restores a filter's PARAMETERS, never its on/off
  state: every filter starts off, even if config.json says enabled.
* A tracker action is off unless it says otherwise, and one with no script
  never fires.
"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app.main as m
from app.scripts import ScriptEngine
from app.trackers import ChannelTracker, TrackerAction

fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f" {info}"))
    if not cond:
        fails.append(name)


# ── filters ──
cfg = {"filters": {"filters": {
    "threshold": {"enabled": True, "params": {"value": 77}},
    "clahe": {"enabled": True, "params": {"clip_limit": 3}},
    "gaussian": {"params": {"kernel": 5}},
}}}
m._apply_startup_defaults(cfg)
on = [f["name"] for f in m._filter_pipeline.filters if f["enabled"]]
check("no filter starts on, whatever the saved config says", on == [], on)
thr = m._filter_pipeline.get("threshold")
check("saved parameters are still restored", thr["params"]["value"] == 77
      and m._filter_pipeline.get("gaussian")["params"]["kernel"] == 5, thr["params"])

# ── tracker actions ──
check("a TrackerAction is off by default", TrackerAction(command="x").enabled is False)
t = ChannelTracker.from_dict({"name": "t", "type": "gate", "gates": [], "actions": [{"command": "x"}]})
check("a saved action without an 'enabled' key loads off", t.actions[0].enabled is False)

calls = []


async def fake_load(name):
    calls.append(name)
    return []


async def fire(action):
    tr = ChannelTracker(name="zz", type="gate", actions=[action])
    m._tracker_engine.trackers["zz"] = tr
    m._script_engine = ScriptEngine(None, None)
    real = m._load_script_cached
    m._load_script_cached = lambda n: calls.append(n) or []
    try:
        await m._handle_edge_event(SimpleNamespace(tracker_name="zz", edge_event="rising"))
    finally:
        m._load_script_cached = real
        m._tracker_engine.trackers.pop("zz", None)


async def main():
    await fire(TrackerAction(command="", edge="rising", enabled=True))
    check("an enabled action with no script never fires", calls == [], calls)
    await fire(TrackerAction(command="x", edge="rising", enabled=False))
    check("a disabled action never fires", calls == [], calls)
    await fire(TrackerAction(command="x", edge="rising", enabled=True))
    check("an enabled action with a script fires", calls == ["x"], calls)

asyncio.run(main())
print("\nFAILED: " + ", ".join(fails) if fails else "\nall ok")
sys.exit(1 if fails else 0)
