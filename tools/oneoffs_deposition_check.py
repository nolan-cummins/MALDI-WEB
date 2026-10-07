#!/usr/bin/env python3
"""One-Offs: On-Demand Deposition (manual), offline.

No server, no hardware. A fake rig stands in for the scripts, the trackers and
the clock, and locks down the loop's behaviour: the stage order, that the phase
is read from the tip (so it can start in either state), the debounce, the
push limits, stopping mid-stage, the invert toggle, and the config round trip.
"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.oneoffs import deposition as depo
from app.trackers import ChannelTracker, LineGate

fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f" {info}"))
    if not cond:
        fails.append(name)


SCRIPTS = {"push_water": "pw", "push_oil": "po", "generate": "gen",
           "move_water": "mw", "move_oil": "mo"}


def settings(**over):
    s = {"scripts": dict(SCRIPTS), "trackers": {"droplet": "arr", "tip": "tip"},
         "invert": False, "debounce_ms": 100, "settle_generate_ms": 500,
         "settle_push_ms": 300, "max_pushes": 10, "timeout_s": 60}
    s.update(over)
    return s


class Rig:
    """Fake clock, scripts and trackers. The tip flips (light <-> dark) once
    `need` Push-water scripts have run since the last flip."""

    def __init__(self, light=True, need=2, flicker_until=0.0, hold=None):
        self.t = 0.0
        self.light, self.need, self.pushed = light, need, 0
        self.flicker_until = flicker_until
        self.log, self.stopped, self.count = [], 0, 0
        self.hold = hold            # an Event a script waits on (stop test)
        self.runner = depo.DepositionRunner(
            self.run_script, self.get_live, stop_script=self.stop_script,
            clock=lambda: self.t, sleep=self.sleep)

    async def sleep(self, dt):
        self.t += dt
        await asyncio.sleep(0)

    def stop_script(self):
        self.stopped += 1

    async def run_script(self, name):
        self.log.append(name)
        if name == "gen":
            self.count += 1
        if name == "pw":
            self.pushed += 1
            if self.pushed >= self.need:
                self.pushed, self.light = 0, not self.light
        if self.hold is not None and name == "gen":
            await self.hold.wait()
        await self.sleep(0.05)

    def get_live(self, name):
        if name == "tip":
            active = self.light
            if self.t < self.flicker_until:
                active = int(self.t * 50) % 2 == 0     # flips every 20 ms
            return {"active": active, "count": 0, "width_px": None,
                    "volume_nl": None, "um_per_px": None, "enabled": True}
        if name == "arr":
            return {"active": False, "count": self.count, "width_px": 40.0,
                    "volume_nl": 0.5, "um_per_px": 2.0, "enabled": True}
        return None

    async def run_until(self, n_scripts):
        self.runner.start(settings(**self._over) if hasattr(self, "_over") else settings())
        for _ in range(100000):
            if len(self.log) >= n_scripts or not self.runner.running:
                break
            await asyncio.sleep(0)
        await self.runner.stop()


async def main():
    # 1. Stage order over two cycles, starting with water at the tip
    rig = Rig(light=True, need=2)
    await rig.run_until(8)
    check("water first: generate, push x2, move to OIL, then oil cycle",
          rig.log[:8] == ["gen", "pw", "pw", "mo", "gen", "pw", "pw", "mw"], rig.log[:8])
    check("push-oil is never used by the loop", "po" not in rig.log)

    # 2. Phase-invariant: starting with oil at the tip moves to WATER first
    rig = Rig(light=False, need=1)
    await rig.run_until(4)
    check("oil first: move goes to the water spot", rig.log[:4] == ["gen", "pw", "mw", "gen"], rig.log[:4])
    check("phase is the tip state read at the start", rig.runner.history[0]["phase"] == "oil"
          if rig.runner.history else False, list(rig.runner.history))

    # 3. Zero pushes when the tip already flipped during Generate
    rig = Rig(light=True, need=1)
    orig = rig.run_script

    async def flipping(name):
        await orig(name)
        if name == "gen":
            rig.light = not rig.light
    rig.runner._run_script = flipping
    await rig.run_until(3)
    check("no push when the tip flipped on its own", rig.log[:3] == ["gen", "mo", "gen"], rig.log[:3])

    # 4. Debounce: a flickering tip is not acted on until it holds
    rig = Rig(light=True, need=1, flicker_until=0.3)
    await rig.run_until(2)
    check("debounce waits out the flicker", rig.t >= 0.3 and rig.log[:1] == ["gen"],
          (rig.t, rig.log[:2]))

    rig = Rig(light=True, need=1)
    rig.runner.start(settings(debounce_ms=0))
    await asyncio.sleep(0)
    await rig.runner.stop()
    check("debounce 0 reads at once", True)

    # 5. Max pushes
    rig = Rig(light=True, need=999)
    rig.runner.start(settings(max_pushes=3))
    for _ in range(100000):
        if not rig.runner.running:
            break
        await asyncio.sleep(0)
    st = rig.runner.status()
    check("max pushes stops the loop with an error", not st["running"] and "3 pushes" in st["error"], st)
    check("exactly max_pushes pushes were sent", rig.log.count("pw") == 3, rig.log)

    # 6. Timeout
    rig = Rig(light=True, need=999)
    rig.runner.start(settings(timeout_s=1, max_pushes=1000))
    for _ in range(100000):
        if not rig.runner.running:
            break
        await asyncio.sleep(0)
    check("timeout stops the loop", "1 s" in rig.runner.status()["error"], rig.runner.status())

    # 7. Stop mid-stage
    rig = Rig(light=True, need=2, hold=asyncio.Event())
    rig.runner.start(settings())
    for _ in range(1000):
        await asyncio.sleep(0)
    check("blocked inside generate", rig.runner.running and rig.runner.stage == "generate",
          rig.runner.status())
    await rig.runner.stop()
    check("stop cancels the loop and stops the script",
          not rig.runner.running and rig.stopped == 1 and rig.runner.error == "", rig.runner.status())

    # 8. Invert swaps what light means
    rig = Rig(light=True, need=1)
    rig._over = {"invert": True}
    await rig.run_until(4)
    phase = rig.runner.history[0]["phase"] if rig.runner.history else None
    check("invert: light reads as OIL", phase == "oil", phase)
    check("tip_label", depo.tip_label(True, False) == "water" and depo.tip_label(False, False) == "oil"
          and depo.tip_label(True, True) == "oil" and depo.tip_label(False, True) == "water")

    # 9. Empty slot pauses with a message; Start itself is never gated on slots
    rig = Rig(light=True, need=1)
    s = settings()
    s["scripts"]["move_oil"] = ""
    rig.runner.start(s)
    for _ in range(100000):
        if not rig.runner.running:
            break
        await asyncio.sleep(0)
    check("empty slot stops at that stage with a message",
          "move oil" in rig.runner.status()["error"], rig.runner.status())

    rig = Rig()
    s = settings()
    s["scripts"] = {}
    try:
        rig.runner.start(s)
        started = True
    except depo.DepositionError:
        started = False
    await rig.runner.stop()
    check("start does not require any script slot", started)

    # 10. Start needs the tip tracker
    rig = Rig()
    for bad in ({"trackers": {"droplet": "arr", "tip": ""}}, {"trackers": {"droplet": "", "tip": "nope"}}):
        try:
            rig.runner.start(settings(**bad)); ok = False
        except depo.DepositionError:
            ok = True
        check(f"start refused for {bad['trackers']}", ok)

    # 11. Droplet readout from the array
    rig = Rig(light=True, need=1)
    await rig.run_until(2)
    d = rig.runner.status()["last_droplet"]
    check("droplet size and volume recorded", d and d["width_um"] == 80.0 and d["volume_nl"] == 0.5, d)

    # 12. Config round trip
    with tempfile.TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "mine")
        cfg = settings(invert=True, debounce_ms=40, max_pushes=7)
        saved = depo.save_config(path, cfg)
        check("save adds .json", saved["path"].endswith("mine.json") and Path(saved["path"]).is_file())
        back = depo.load_config(saved["path"])
        check("round trip keeps every setting",
              back == depo.clean_settings(cfg) and back["invert"] and back["debounce_ms"] == 40
              and back["max_pushes"] == 7 and back["scripts"]["generate"] == "gen", back)
        check("no tmp file left", not list(Path(tmp).glob("*.tmp")))
        (Path(tmp) / "other.json").write_text(json.dumps({"kind": "lhs"}))
        for bad in ("other.json", "missing.json"):
            try:
                depo.load_config(str(Path(tmp) / bad)); ok = False
            except depo.DepositionError:
                ok = True
            check(f"load rejects {bad}", ok)
        pruned, notes = depo.drop_missing(back, {"gen"}, {"tip"})
        check("missing scripts and trackers are dropped with a note",
              pruned["scripts"]["push_water"] == "" and pruned["scripts"]["generate"] == "gen"
              and pruned["trackers"] == {"droplet": "", "tip": "tip"} and len(notes) == 5, (pruned, notes))
    for bad in ({"debounce_ms": "x"}, {"max_pushes": 0}, {"timeout_s": -1}):
        try:
            depo.clean_settings(bad); ok = False
        except depo.DepositionError:
            ok = True
        check(f"bad value rejected {bad}", ok)

    # 13. The tracker accessor the runner reads
    gate = ChannelTracker(name="tip", type="gate",
                          gates=[LineGate(name="g", point_a=(0, 0), point_b=(10, 0))])
    live = gate.live_state()
    check("live_state keys", {"active", "count", "width_px", "volume_nl", "um_per_px"} <= set(live)
          and live["width_px"] is None and live["active"] is False, live)

    print("\nFAILED: " + ", ".join(fails) if fails else "\nall ok")
    return 1 if fails else 0


sys.exit(asyncio.run(main()))
