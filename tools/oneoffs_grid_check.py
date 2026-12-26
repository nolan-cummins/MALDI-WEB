"""Array-wise (hybrid) one-off, offline: no server, camera, pumps or stage.

    python tools/oneoffs_grid_check.py
"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.commands import (CommandError, bind_vars, script_vars,   # noqa: E402
                          validate_script)
from app.scripts import (ScriptEngine, ScriptError, list_scripts,  # noqa: E402
                         load_script, save_script)

fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        fails.append(name)


def raises(exc, fn):
    try:
        fn()
    except exc as e:
        return str(e)
    return None


# ── 1. script variables ─────────────────────────────────────────
TEMPLATE = [{"set_pressure": {"channel": 2, "pressure": "$P"}}, {"wait": "$T"},
            {"loop": {"count": "$N", "commands": [{"move_x": "$D"}, {"wait": "$T"}]}},
            {"zero_pressure": {"channel": 2}}]
check("variables are found in order, once each", script_vars(TEMPLATE) == ["P", "T", "N", "D"],
      script_vars(TEMPLATE))
check("a template is refused by strict validation",
      "has no value" in (raises(CommandError, lambda: validate_script(TEMPLATE)) or ""))
check("a template validates when variables are allowed",
      validate_script(TEMPLATE, allow_vars=True) is TEMPLATE)
check("a variable cannot stand for a choice",
      "cannot be a variable" in (raises(CommandError, lambda: validate_script(
          [{"move_abs": {"axis": "$A", "distance": 1}}], allow_vars=True)) or ""))
bound = bind_vars(TEMPLATE, {"P": 620.0, "T": 250, "N": 2.0, "D": -5})
check("bind puts the numbers in", bound[0]["set_pressure"]["pressure"] == 620.0
      and bound[1] == {"wait": 250} and bound[2]["loop"]["count"] == 2, bound)
check("bind leaves the template alone", TEMPLATE[1] == {"wait": "$T"})
check("a missing value is an error",
      "Variable D has no value" in (raises(CommandError, lambda: bind_vars(
          TEMPLATE, {"P": 1, "T": 1, "N": 1})) or ""))
check("a bound value is validated (negative pressure)",
      raises(CommandError, lambda: bind_vars(TEMPLATE, {"P": -1, "T": 1, "N": 1, "D": 1})) is not None)
check("a bound value is validated (non-integer count)",
      raises(CommandError, lambda: bind_vars(TEMPLATE, {"P": 1, "T": 1, "N": 1.5, "D": 1})) is not None)

with tempfile.TemporaryDirectory() as td:
    d = Path(td)
    save_script(d, "tmpl", TEMPLATE)
    save_script(d, "plain", [{"wait": 1}])
    listed = {s["name"]: s["vars"] for s in list_scripts(d)}
    check("the list names each script's variables",
          listed == {"plain": [], "tmpl": ["P", "T", "N", "D"]}, listed)
    check("a template loads back unchanged", load_script(d, "tmpl") == TEMPLATE)
    save_script(d, "tmpl", [{"wait": 5}])
    check("the variable cache follows the file",
          {s["name"]: s["vars"] for s in list_scripts(d)}["tmpl"] == [])

steps = []
engine = ScriptEngine(None, None)
engine.on_step = lambda name, value, t: steps.append((name, value, t))
msg = raises(ScriptError, lambda: asyncio.run(engine.run(TEMPLATE)))
check("the engine refuses an unbound template", msg and "P, T, N, D" in msg, msg)
check("nothing ran", steps == [])
asyncio.run(engine.run(bind_vars(TEMPLATE, {"P": 5, "T": 1, "N": 2, "D": 3})))
names = [s[0] for s in steps]
check("every command is logged, loop children included, the loop itself not",
      names == ["set_pressure", "wait", "move_x", "wait", "move_x", "wait", "zero_pressure"], names)
check("step times never go backwards", all(a[2] <= b[2] for a, b in zip(steps, steps[1:])))

# ── 2. geometry, order, waits ───────────────────────────────────
from app.oneoffs import gridarray as ga   # noqa: E402

GRID = ga.clean_grid({"origin_steps": {"x": 1000, "y": 50, "z": -200}, "dir_x": -1, "dir_z": 1,
                      "pitch_x_um": 620, "pitch_z_um": 310, "rows": 3, "cols": 4,
                      "um_per_step": 0.62})
check("-X columns go down in X, +Z rows go up in Z",
      ga.cell_steps(GRID, 2, 3) == {"x": 1000 - 3000, "z": -200 + 1000}, ga.cell_steps(GRID, 2, 3))
check("the origin cell is the origin", ga.cell_steps(GRID, 0, 0) == {"x": 1000, "z": -200})
odd = ga.clean_grid({**GRID, "pitch_x_um": 100})
check("steps are rounded per cell, never accumulated",
      [ga.cell_steps(odd, 0, c)["x"] for c in range(4)] == [1000, 839, 677, 516],
      [ga.cell_steps(odd, 0, c)["x"] for c in range(4)])
check("totals", ga.totals_um(GRID) == (1860, 620))
check("bad input is refused, not clamped",
      all(raises(ga.GridError, lambda g=g: ga.clean_grid({**GRID, **g}))
          for g in ({"rows": 0}, {"cols": 201}, {"pitch_x_um": 0}, {"dir_x": 2}, {"rows": 2.5})))
KEYS = [ga.cell_key(r, c) for r in range(2) for c in range(3)]
check("rows first, serpentine",
      ga.order_cells(KEYS) == [(0, 0), (0, 1), (0, 2), (1, 2), (1, 1), (1, 0)], ga.order_cells(KEYS))
check("columns first, no serpentine",
      ga.order_cells(KEYS, "cols", False) == [(0, 0), (1, 0), (0, 1), (1, 1), (0, 2), (1, 2)])
W = ga.clean_waits({"settle": 5, "cell": 100, "row": 1000, "col": 10})
check("waits add: same row", ga.wait_after(W, (0, 0), (0, 1)) == 110)
check("waits add: row change only", ga.wait_after(W, (0, 2), (1, 2)) == 1100)
check("waits add: both change", ga.wait_after(W, (0, 2), (1, 0)) == 1110)
check("the last cell gets the cell wait only", ga.wait_after(W, (1, 0), None) == 100)
p = ga.plan_cell(GRID, TEMPLATE, {n: {"base": 10, "d_col": 2, "d_row": 100} for n in "PTND"},
                 {"base": 0, "d_col": 0, "d_row": 62}, 2, 3)
check("a cell's values are base + d_col*col + d_row*row",
      p["vars"]["P"] == 216 and p["y_um"] == 124 and p["target_steps"]["y"] == 50 + 200, p)
check("flatten expands loops", len(ga.flatten(p["body"])) == 3 + 2 * 216, len(ga.flatten(p["body"])))
paths = ga.marker_paths_um(GRID, 100, 300)
check("marker a: corner outside the box, legs back along the edges, closed into a triangle",
      paths["a"] == [(200, -100), (-100, -100), (-100, 200), (200, -100)], paths["a"])
check("marker d mirrors it, as an open L", paths["d"] == [(1660, 720), (1960, 720), (1960, 420)], paths["d"])
up = ga.marker_paths_um({**GRID, "dir_z": -GRID["dir_z"]}, 100, 300)
check("rows the other way: the triangle is the last row's corner (top-left in the preview)",
      [n for n, p in up.items() if len(p) == 4] == ["c"] and up["c"][0] == up["c"][-1], up["c"])
check("a zero offset is refused", raises(ga.GridError, lambda: ga.clean_markers({"offset_um": 0, "pressure": 1})))
check("a zero marker pressure is refused (nothing would spray)",
      "Pressure" in (raises(ga.GridError, lambda: ga.clean_markers({"pressure": 0})) or ""))

# ── 3. the runner, on a fake rig ────────────────────────────────
from app.commands import int_vars, script_npv, strip_npv, validate_command   # noqa: E402


class Rig:
    """Stage, pumps, script engine and clock, all fake. The stage reaches its
    target during the next sleep unless `stuck`."""

    def __init__(self, has_stage=True):
        self.t = 0.0
        self.pos = {"x": 0.0, "y": 0.0, "z": 0.0}
        self.target = dict(self.pos)
        self.setpoints = [0.0, 0.0]
        self.settings = {a: {"speed": 1000, "accel": 500} for a in "xyz"}
        self.events, self.has, self.stuck, self.hold, self.waiting = [], has_stage, False, False, False
        self.runner, self.hold_script, self.lag = None, False, 0

    def perf(self):
        self.t += 1e-6
        return int(self.t * 1e9)

    async def sleep(self, s):
        self.t += s
        if self.lag > 0:                 # still one step short of everywhere
            self.lag -= 1
            self.pos = {a: v - 1.0 for a, v in self.target.items()}
        elif not self.stuck:
            self.pos = dict(self.target)
        self.waiting = True
        while self.hold:
            await asyncio.sleep(0)
        self.waiting = False
        await asyncio.sleep(0)

    def command(self, cmd):
        name, value = validate_command(cmd)
        self.events.append((name, value))
        if name == "move_abs":
            self.target[value["axis"]] = float(value["distance"])
        elif name == "set_pressure":
            self.setpoints[value["channel"] - 1] = value["pressure"]
        elif name == "zero_pressure":
            self.setpoints[value["channel"] - 1] = 0.0
        elif name == "set_stage":
            self.settings[value["axis"]].update({k: v for k, v in value.items() if k != "axis"})
        self.runner.on_command({"name": name.replace("zero_pressure", "set_pressure"), **value,
                                "hardware_sent": True})

    async def run_script(self, body, on_step):
        self.events.append(("script", None))
        for cmd in strip_npv(body):                 # as ScriptEngine.run
            name, value = validate_command(cmd)
            on_step(name, value, self.perf())
            if name == "wait":
                self.hold = self.hold_script     # a test can freeze the run here
                await self.sleep(value["ms"] / 1000)
            else:
                self.command({name: value})

    def hooks(self, clips=None):
        return ga.GridHooks(
            run_script=self.run_script, stop_script=lambda: self.events.append(("stop_script", None)),
            command=self.command, position=lambda: dict(self.pos if self.has else self.target),
            has_stage=lambda: self.has, stage_settings=lambda: self.settings,
            pump_setpoints=lambda: list(self.setpoints),
            stage_stop=lambda: self.events.append(("stage_stop", None)),
            clips=clips, perf_ns=self.perf, wall=lambda: 1.7e9 + self.t, clock=lambda: self.t,
            sleep=self.sleep)


class FakeClips:
    def __init__(self, rig, run_dir):
        self.rig, self.dir, self.ready, self.cbs, self.is_open = rig, run_dir, False, [], False

    async def arm(self):
        self.rig.events.append(("arm", None))
        self.ready = True

    def note(self, event):
        self.rig.events.append(("note", event))

    def open(self, key, on_done, meta=None, end_meta=None):
        if self.is_open:                 # handed over: the one open ends here
            self.rig.events.append(("handover", end_meta))
        self.rig.events.append(("open", key))
        self.rig.meta = meta
        self.is_open = True
        # As on the rig: the previous clip finishes encoding while this one records.
        while self.cbs:
            self.cbs.pop(0)({"clip_state": "done", "lossy": False, "frames_dropped": 0})
        self.cbs.append(on_done)
        return {"clip": f"{self.dir.name}/clip_{key}", "clip_state": "encoding"}

    def close(self, meta=None):
        if self.is_open:
            self.rig.events.append(("close", meta))
        self.is_open = False

    async def finish(self):
        self.rig.events.append(("finish", None))
        for cb in self.cbs:
            cb({"clip_state": "done", "lossy": False, "frames_dropped": 0})


def make(folder, has_stage=True):
    rig = Rig(has_stage)
    store = ga.GridStore()
    store.load(str(folder))
    runner = ga.GridRunner(store, rig.hooks(lambda run_dir, record: FakeClips(rig, run_dir)))
    rig.runner = runner
    return rig, store, runner


async def idle(runner):
    while runner.busy:
        await asyncio.sleep(0)
    for _ in range(5):
        await asyncio.sleep(0)       # background clip finishes


PLAIN = [{"set_pressure": {"channel": 2, "pressure": 600}}, {"wait": 250},
         {"zero_pressure": {"channel": 2}}]
SPRAY = [{"set_pressure": {"channel": 2, "pressure": "$P"}}, {"wait": 50},
         {"zero_pressure": {"channel": 2}}]


async def runner_checks(td: Path):
    # manual
    rig, store, runner = make(td / "a")
    check("no grid yet", raises(ga.GridError, lambda: runner.start_move("r0c0")))
    store.define(GRID)
    check("grid_data.json is written", (td / "a" / ga.FILE).is_file())
    msg = raises(ga.GridError, lambda: runner.start_manual("r1c2", "plain", PLAIN))
    check("a manual run needs the stage at the cell", msg and "Move to it first" in msg, msg)
    runner.start_move("r1c2")
    await idle(runner)
    check("Move to goes to the cell, X and Z only",
          rig.pos == {"x": 1000 - 2000, "y": 0.0, "z": -200 + 500}, rig.pos)
    check("a template is refused in manual",
          "automatic" in (raises(ga.GridError, lambda: runner.start_manual("r1c2", "t", SPRAY)) or ""))
    runner.start_manual("r1c2", "plain", PLAIN)
    await idle(runner)
    run = store.data["cells"]["r1c2"]["runs"][0]
    rows = [(s["cmd"], s["target"], s["value"]) for s in run["steps"]]
    check("the timeline has every call and the wait",
          rows == [("set_pressure", 2, 600.0), ("wait", None, 250.0), ("zero_pressure", 2, 0.0)], rows)
    check("hardware rows say whether they were sent",
          [s.get("sent") for s in run["steps"]] == [True, None, True], run["steps"])
    check("the run is done, timed and anchored",
          run["status"] == "done" and run["t_start_ns"] < run["steps"][0]["t_ns"] < run["t_end_ns"]
          and run["clock"]["unix_time"] > 1e9 and run["mode"] == "manual")
    check("a done cell asks before a re-run",
          "NEEDS_CONFIRM" in (raises(ga.GridError, lambda: runner.start_manual("r1c2", "plain", PLAIN)) or ""))
    runner.start_manual("r1c2", "plain", PLAIN, confirm_rerun=True)
    await idle(runner)
    check("a re-run is appended, nothing overwritten", len(store.data["cells"]["r1c2"]["runs"]) == 2)
    check("it survives a reload", ga.GridStore().load(str(td / "a"))["cells"]["r1c2"]["runs"][1]["status"] == "done")

    # automatic, split
    rig.events.clear()
    req = {"cells": ["r0c0", "r0c1", "r1c0", "r1c1"], "script": "spray", "split": True,
           "vars": {"P": {"base": 100, "d_col": 10, "d_row": 1}},
           "y_um": {"base": 0, "d_col": 0, "d_row": 62},
           "waits_ms": {"settle": 5, "cell": 20, "row": 300, "col": 0},
           "stage": {"speed": 4000}}
    bad = {**req, "vars": {"P": {"base": 5, "d_col": -10, "d_row": 0}}}
    check("a plan with a bad cell is refused whole",
          "r0c1" in (raises(ga.GridError, lambda: runner.start_auto(bad, SPRAY)) or ""))
    check("and nothing moved", rig.events == [])
    check("a missing variable is refused",
          "variable P" in (raises(ga.GridError, lambda: runner.start_auto({**req, "vars": {}}, SPRAY)) or ""))
    # Writes of grid_data.json belong in travel or after the run, never between
    # a clip's open and its close (they stretched the waits on the rig).
    in_cell, write_in_cell, real_save = [False], [], store.save
    rig_open, rig_close = FakeClips.open, FakeClips.close
    FakeClips.open = lambda self, *a: (in_cell.__setitem__(0, True), rig_open(self, *a))[1]
    FakeClips.close = lambda self: (rig_close(self), in_cell.__setitem__(0, False))[0]
    store.save = lambda: (write_in_cell.append(in_cell[0]), real_save())[1]
    runner.start_auto(req, SPRAY)
    await idle(runner)
    store.save, FakeClips.open, FakeClips.close = real_save, rig_open, rig_close
    check("an auto run writes grid_data.json only between cells or after, never inside one",
          write_in_cell and not any(write_in_cell), write_in_cell)
    kinds = [e[0] for e in rig.events if e[0] in ("arm", "move_abs", "open", "script", "close", "finish")]
    cell_seq = ["move_abs"] * 3 + ["open", "script", "close"]
    check("per cell: move, open, script, close; armed before the first move; finish last",
          kinds == ["arm"] + cell_seq * 4 + ["finish"], kinds)
    entry = store.data["auto_runs"][-1]
    check("the run is recorded with its settings",
          entry["status"] == "done" and entry["cells"] == ["r0c0", "r0c1", "r1c1", "r1c0"]
          and entry["waits_ms"]["row"] == 300 and entry["split_recording"], entry)
    got = {k: store.data["cells"][k]["runs"][-1] for k in entry["cells"]}
    check("each cell got its own value", [got[k]["vars"]["P"] for k in entry["cells"]] == [100, 110, 111, 101])
    check("Y follows the row", [got[k]["target_steps"]["y"] for k in entry["cells"]] == [50, 50, 150, 150])
    auto_waits = [[s["value"] for s in got[k]["steps"] if s.get("source") == "auto"] for k in entry["cells"]]
    check("settle then the summed wait, per cell",
          auto_waits == [[5, 20], [5, 320], [5, 20], [5, 20]], auto_waits)
    check("clips are named, then marked done by the encoder",
          all(got[k]["clip"].endswith(f"clip_{k}") and got[k]["clip_state"] == "done" for k in got))
    check("clip opens after arrival and closes before the end is stamped",
          all(g["t_arrived_ns"] <= g["t_clip_open_ns"] <= g["t_start_ns"] < g["t_end_ns"]
              <= g["t_clip_close_ns"] for g in got.values()))
    check("stage speed is applied, then restored",
          rig.settings["x"]["speed"] == 1000 and ("set_stage", {"axis": "x", "speed": 4000.0}) in rig.events)
    return rig, store, runner


async def stop_checks(td: Path, rig, store, runner):
    req = {"cells": ["r2c0", "r2c1"], "script": "spray", "vars": {"P": {"base": 300}},
           "waits_ms": {"cell": 1000}}
    rig.events.clear()
    rig.hold_script = True               # freeze inside the script's wait
    runner.start_auto(req, SPRAY)
    for _ in range(200):
        await asyncio.sleep(0)
        if rig.waiting and rig.setpoints[1] == 300:
            break
    check("the run is busy mid-cell", runner.busy and runner.status()["cell"] == "r2c0", runner.status())
    check("a second job is refused while busy",
          "BUSY" in (raises(ga.GridError, lambda: runner.start_move("r0c0")) or ""))
    stop = asyncio.ensure_future(runner.stop())
    await asyncio.sleep(0)
    rig.hold = rig.hold_script = False
    await stop
    tail = [e for e in rig.events if e[0] in ("stop_script", "set_pressure", "stage_stop")][-4:]
    check("Stop: script, then every pump to zero, then the stage",
          [e[0] for e in tail] == ["stop_script", "set_pressure", "set_pressure", "stage_stop"]
          and rig.setpoints == [0.0, 0.0], tail)
    check("Stop never re-zeroes or moves the stage",
          not any(e[0] in ("stage_zero", "move_abs") for e in rig.events[-4:]))
    run = store.data["cells"]["r2c0"]["runs"][-1]
    check("the cell is recorded as stopped and stays pending",
          run["status"] == "stopped" and not store.is_done("r2c0"), run["status"])
    check("the zero orders are in its timeline",
          [s["value"] for s in run["steps"] if s.get("source") == "stop"] == [0.0, 0.0], run["steps"])
    check("the run entry says stopped; the next cell never ran",
          store.data["auto_runs"][-1]["status"] == "stopped" and "r2c1" not in store.data["cells"])

    rig.lag = 4                          # the real stage's last step, seen late
    runner.start_move("r0c2")
    for _ in range(3):
        await asyncio.sleep(0)
    check("one step short of the target is not arrived", runner.busy and rig.lag < 4, rig.lag)
    await idle(runner)
    check("arrived means on the target", rig.lag == 0 and rig.pos["x"] == rig.target["x"], rig.pos)

    rig.stuck = True
    runner.start_move("r0c3")
    await idle(runner)
    check("a stage that never arrives is an error, and pumps are zeroed",
          "did not arrive" in runner.error and rig.events[-1][0] == "stage_stop", runner.error)
    rig.stuck = False

    # markers
    rig.events.clear()
    rig.setpoints = [0.0, 40.0]
    settings = {"offset_um": 62, "length_um": 124, "channel": 2, "pressure": 500, "y_um": 31}
    runner.start_markers({"settings": settings})
    await idle(runner)
    a = [e for e in rig.events if e[0] in ("move_abs", "set_pressure")][:11]
    want = [("move_abs", "y", 100), ("move_abs", "x", 1000 - 100), ("move_abs", "z", -200 - 100),
            ("set_pressure", 2, 500.0),
            ("move_abs", "x", 1000 + 100), ("move_abs", "z", -300),
            ("move_abs", "x", 1100), ("move_abs", "z", -200 + 100),
            ("move_abs", "x", 1000 - 100), ("move_abs", "z", -200 - 100),
            ("set_pressure", 2, 40.0)]
    flat = [(n, v.get("axis", v.get("channel")), v.get("distance", v.get("pressure"))) for n, v in a]
    check("marker a: to leg A, pressure on, corner, leg B, back to the start, pressure back", flat == want, flat)
    corners = store.data["markers"]["corners"]
    check("all four markers are done, with timelines (the triangle has one more move)",
          all(corners[c]["done"] and len(corners[c]["steps"]) == (11 if c == "a" else 9) for c in ga.CORNERS),
          {c: len(corners[c]["steps"]) for c in ga.CORNERS})
    check("nothing left to spray", "already sprayed" in (raises(ga.GridError, lambda: runner.start_markers(
        {"settings": settings})) or ""))
    check("a respray asks first", "NEEDS_CONFIRM" in (raises(ga.GridError, lambda: runner.start_markers(
        {"settings": settings, "corners": ["a"]})) or ""))

    # Record off: the run happens, nothing is kept
    before, rig.events[:] = json.dumps(store.data), []
    runner.start_auto({"cells": ["r0c0", "r2c3"], "script": "spray", "vars": {"P": {"base": 300}}, "split": True,
                       "save": False}, SPRAY)
    await idle(runner)
    kinds = [e[0] for e in rig.events]
    check("a test run moves and runs the script, done cells included, without a question",
          kinds.count("script") == 2 and "move_abs" in kinds and not runner.error, (kinds, runner.error))
    check("and makes no clip", not {"arm", "open"} & set(kinds), kinds)
    runner.start_manual("r2c3", "plain", PLAIN, split=True, save=False)
    await idle(runner)
    check("a manual test too", not runner.error and "arm" not in [e[0] for e in rig.events], runner.error)
    check("and nothing is logged", json.dumps(store.data) == before)

    # editing the grid
    store.define({**GRID, "rows": 5})
    check("growing the grid keeps every cell", len(store.data["cells"]["r1c2"]["runs"]) == 2)
    check("and retires the old brackets", store.data["markers"]["corners"] == {}
          and len(store.data["markers"]["history"]) == 1)
    msg = raises(ga.GridError, lambda: store.define({**GRID, "pitch_x_um": 700}))
    check("changing the pitch under recorded cells asks first", msg and "NEEDS_CONFIRM" in msg, msg)
    check("shrinking past a recorded cell asks first",
          "NEEDS_CONFIRM" in (raises(ga.GridError, lambda: store.define({**GRID, "rows": 1})) or ""))
    store.define({**GRID, "pitch_x_um": 700}, confirm=True)
    archived = list((td / "a").glob("grid_data_*.json"))
    check("confirmed: the old file is archived and a new grid starts",
          len(archived) == 1 and store.data["cells"] == {} and store.grid["pitch_x_um"] == 700)
    check("the archive still holds the runs",
          len(json.loads(archived[0].read_text())["cells"]["r1c2"]["runs"]) == 2)

    # no stage hardware: desired state only
    rig2, store2, runner2 = make(td / "b", has_stage=False)
    store2.define(GRID)
    runner2.start_move("r0c1")
    await idle(runner2)
    runner2.start_manual("r0c1", "plain", PLAIN)
    await idle(runner2)
    check("without a stage the run still completes on commanded positions",
          store2.is_done("r0c1") and runner2.error == "", runner2.error)

    # reset
    kept = store2.reset()
    on_disk = json.loads((td / "b" / ga.FILE).read_text())
    check("Reset grid archives a file that holds runs, and leaves no grid",
          kept and (td / "b" / kept).is_file() and store2.grid is None and on_disk["grid"] is None
          and on_disk["cells"] == {} and json.loads((td / "b" / kept).read_text())["cells"]["r0c1"]["runs"], kept)
    store2.define(GRID)
    check("resetting a grid with no runs archives nothing", store2.reset() is None
          and len(list((td / "b").glob("grid_data_*.json"))) == 1)


NPV = {"oil": "hexadecane", "temp_C": 22}
NPVS = [{"non_programmable_variables": NPV}, {"set_pressure": {"channel": 2, "pressure": "$P"}},
        {"wait": "$T"}, {"zero_pressure": {"channel": 2}}]


async def npv_lhs_checks(td: Path):
    check("non-programmable variables validate at the top level",
          validate_script(NPVS, allow_vars=True) is NPVS and script_npv(NPVS) == NPV
          and script_vars(NPVS) == ["P", "T"])
    check("not inside a loop", "top level" in (raises(CommandError, lambda: validate_script(
        [{"loop": {"count": 2, "commands": [{"non_programmable_variables": {"a": 1}}]}}])) or ""))
    check("a name cannot be both", "both" in (raises(CommandError, lambda: validate_script(
        [{"non_programmable_variables": {"P": 1}}, {"wait": "$P"}], allow_vars=True)) or ""))
    check("values are numbers or text", raises(CommandError, lambda: validate_script(
        [{"non_programmable_variables": {"a": [1]}}])) is not None)
    var_npv = [{"non_programmable_variables": {"voltage": "$voltage", "tip": "A"}}, {"wait": "$T"}]
    check("a value set by hand can be a variable, filled in per run",
          validate_script(var_npv, allow_vars=True) is var_npv and script_vars(var_npv) == ["voltage", "T"]
          and script_npv(var_npv) == {"tip": "A"}
          and script_npv(bind_vars(var_npv, {"voltage": 3.5, "T": 1})) == {"voltage": 3.5, "tip": "A"}
          and ga.bind_cell({**GRID, "rows": 4}, var_npv, {"voltage": 3.5, "T": 1}, 0, 0, 0)["vars"]
              == {"tip": "A", "voltage": 3.5, "T": 1})
    check("...but it must be given one", "voltage" in (raises(CommandError, lambda: validate_script(var_npv)) or ""))
    check("integer variables are found, loops included", int_vars(
        [{"loop": {"count": "$N", "commands": [{"zero_pressure": {"channel": "$C"}}, {"wait": "$T"}]}}])
        == {"N", "C"})
    await ScriptEngine(None, None).run([{"non_programmable_variables": NPV}, {"wait": 1}])
    check("the engine runs a script that has them (they are skipped)", True)

    rig, store, runner = make(td / "c")
    store.define({**GRID, "rows": 4})
    plain_npv = [{"non_programmable_variables": NPV}, *PLAIN]
    runner.start_move("r0c0")
    await idle(runner)
    runner.start_manual("r0c0", "plain_npv", plain_npv)
    await idle(runner)
    check("a manual run records them as its vars", store.data["cells"]["r0c0"]["runs"][-1]["vars"] == NPV)

    keys = [ga.cell_key(r, c) for r in range(1, 4) for c in range(4)]
    lhs = {"vars": {"P": {"vary": True, "min": 100, "max": 200}, "T": {"min": 5}},
           "y_um": {"vary": True, "min": 0, "max": 62}, "replicates": 3, "seed": 7}
    d = runner.lhs({"cells": keys, "lhs": lhs}, NPVS)
    strata = sorted(int((p["vars"]["P"] - 100) / 100 * 4) for p in d["points"])
    counts = sorted([a[0] for a in d["assign"].values()].count(i) for i in range(4))
    check("LHS: cells // replicates points, one per stratum, each in `replicates` cells",
          d["n_points"] == 4 and strata == [0, 1, 2, 3] and counts == [3] * 4 and not d["unused"], d)
    check("a fixed variable keeps its value", all(p["vars"]["T"] == 5 for p in d["points"]))
    check("the same seed gives the same design", runner.lhs({"cells": keys, "lhs": lhs}, NPVS) == d)
    d13 = runner.lhs({"cells": keys + ["r0c3"], "lhs": lhs}, NPVS)
    check("the remainder is left out", len(d13["unused"]) == 1 and len(d13["assign"]) == 12)
    check("a blank seed picks one and returns it",
          isinstance(runner.lhs({"cells": keys, "lhs": {**lhs, "seed": ""}}, NPVS)["seed"], int))
    check("nothing varied is refused", "vary" in (raises(ga.GridError, lambda: runner.lhs(
        {"cells": keys, "lhs": {"vars": {"P": {"min": 1}, "T": {"min": 1}}}}, NPVS)) or ""))
    req = {"cells": keys, "script": "npvs", "design": "lhs", "lhs": lhs, "split": True}
    p = runner.plan({**req, "cell": keys[0]}, NPVS)
    hit = d["assign"][keys[0]]
    check("the plan of a cell is its LHS point", p["lhs_point"] == hit[0]
          and p["vars"]["P"] == d["points"][hit[0]]["vars"]["P"] and p["vars"]["oil"] == "hexadecane", p)
    runner.start_auto(req, NPVS)
    await idle(runner)
    entry = store.data["auto_runs"][-1]
    check("the auto run records the design and the non-programmable values",
          entry["status"] == "done" and entry["design"] == "lhs" and entry["lhs"]["points"] == d["points"]
          and entry["non_programmable_variables"] == NPV, entry.get("error"))
    runs = [store.data["cells"][k]["runs"][-1] for k in keys]
    check("every cell ran its point, with the non-programmable values in its vars",
          all(r["vars"]["P"] == d["points"][r["lhs_point"]]["vars"]["P"] and r["vars"]["temp_C"] == 22
              and r["y_um"] == d["points"][r["lhs_point"]]["y_um"] for r in runs))
    check("clip.json gets the cell's values", rig.meta and rig.meta["vars"]["oil"] == "hexadecane"
          and "lhs_point" in rig.meta, rig.meta)


class FakeStage:
    """Reaches a target `lag` position reads after the move, or never if stuck."""
    is_connected = True

    def __init__(self, lag=3, stuck=False):
        self.pos, self.lag, self.stuck, self.reads = {"x": 0.0, "y": 0.0, "z": 0.0}, lag, stuck, 0
        self.settings, self.target = {a: {"speed": 1000} for a in "xyz"}, None

    def move_abs(self, axis, v):
        self.target, self.reads = (axis, v), 0

    def move_rel(self, axis, d):
        self.move_abs(axis, self.pos[axis] + d)

    def get_position(self):
        self.reads += 1
        if self.target and not self.stuck and self.reads > self.lag:
            self.pos[self.target[0]] = float(self.target[1])
        return self.pos["x"], self.pos["y"], self.pos["z"]


async def move_unit_checks():
    from app.commands import move_steps, set_um_per_step, var_units
    units = var_units([{"move_rel": {"axis": "y", "distance": "$D", "unit": "um"}}, {"move_x": "$S"},
                       {"loop": {"count": "$N", "commands": [{"wait": "$T"}]}},
                       {"set_pressure": {"channel": 1, "pressure": "$P"}}])
    check("variables know their units", units == {"D": "um", "S": "steps", "N": "int", "T": "ms", "P": "mBar"}, units)
    set_um_per_step(0.5)
    _, v = validate_command({"move_rel": {"axis": "x", "distance": 100, "unit": "um"}})
    check("a µm distance becomes steps at the calibration", move_steps(v) == 200)
    check("steps stay steps", move_steps(validate_command({"move_x": 7})[1]) == 7)
    stage = FakeStage()
    eng = ScriptEngine(None, stage)
    await eng.run([{"move_wait": {"axis": "z", "distance": 50, "unit": "um"}}, {"move_x": 3}])
    check("move_wait in µm goes to the step target and waits until it is reported there",
          stage.pos["z"] == 100 and stage.target == ("x", 3.0), (stage.pos, stage.target))
    stuck = FakeStage(stuck=True)
    eng = ScriptEngine(None, stuck)
    eng.ARRIVE_SLACK_S = 0.05
    err = None
    try:
        await eng.run([{"move_wait": {"axis": "y", "distance": 10}}, {"move_x": 1}])
    except ScriptError as e:
        err = str(e)
    check("a stage that never arrives fails move_wait, and the script stops there",
          err and "did not reach" in err and stuck.target == ("y", 10), err)
    set_um_per_step(0.62)
    d = ga.lhs_design(["r0c0", "r0c1", "r0c2"], {"vars": {"S": {"vary": True, "min": 0, "max": 10}},
                      "y_um": {"vary": False, "min": 0, "max": 0}, "replicates": 1, "seed": 3}, {"S"})
    check("LHS rounds a whole-number variable", all(p["vars"]["S"] == int(p["vars"]["S"]) for p in d["points"]))


async def tilt_checks(td: Path):
    tg = ga.clean_grid({**GRID, "gap_left_um": 300, "gap_right_um": 150})    # span 1860 um
    check("tilt is 0 at column 0 and the gap difference at the last",
          (ga.cell_tilt_um(tg, 0), ga.cell_tilt_um(tg, 1), ga.cell_tilt_um(tg, 3)) == (0, 50, 150))
    check("no gaps, no tilt", ga.cell_tilt_um(GRID, 3) == 0)
    check("the last column's gap alone is refused", raises(
        ga.GridError, lambda: ga.clean_grid({**GRID, "gap_right_um": 3})) is not None)
    check("column 0's alone is a distance, not a tilt",
          ga.cell_tilt_um(ga.clean_grid({**GRID, "gap_left_um": 300}), 3) == 0)
    body = [{"move_wait": {"axis": "y", "distance": 300, "unit": "um"}}, {"move_abs": {"axis": "y", "distance": 10}},
            {"move_abs": {"axis": "x", "distance": 10}}, {"move_rel": {"axis": "y", "distance": 5}},
            {"loop": {"count": 2, "commands": [{"move_wait": {"axis": "y", "distance": 0, "unit": "um"}}]}}]
    out = ga.tilt_body(body, 150, 0.62)
    check("absolute Y moves shift in their own unit, others do not",
          [c[next(iter(c))].get("distance") for c in out[:4]] == [450, round(10 + 150 / 0.62, 3), 10, 5]
          and out[4]["loop"]["commands"][0]["move_wait"]["distance"] == 150, out)
    p = ga.bind_cell(tg, body, {}, 20, 0, 3)
    check("a cell's Y target includes the tilt", p["target_steps"]["y"] == round(50 + 170 / 0.62)
          and p["tilt_um"] == 150 and p["body"][0]["move_wait"]["distance"] == 450, p)

    rig, store, runner = make(td / "t")
    store.define({**GRID, "gap_left_um": 300, "gap_right_um": 150})
    runner.start_move("r0c0"); await idle(runner)
    rig.target["y"] = rig.pos["y"] = 500.0                # the operator's gap, set by hand
    runner.start_move("r1c3"); await idle(runner)
    y3 = rig.pos["y"]
    runner.start_move("r0c0"); await idle(runner)
    check("Move to keeps the operator's gap: Y moves by the tilt only",
          y3 == round(500 + 150 / 0.62) and rig.pos["y"] == 500, (y3, rig.pos["y"]))
    runner.start_move("r1c3", 62); await idle(runner)
    planned = rig.pos["y"]
    check("with a planned Y, Move to goes where a run would",
          planned == ga.bind_cell(store.grid, [], {}, 62, 1, 3)["target_steps"]["y"] == round(50 + 212 / 0.62), planned)
    runner.start_move("r0c0", 0); await idle(runner)
    check("a planned Y of 0 is the origin's Y", rig.pos["y"] == 50, rig.pos)
    seen = []
    command = runner.h.command
    runner.h.command = lambda cmd: (seen.append((next(iter(cmd.values()))["axis"], dict(rig.pos))), command(cmd))
    runner.start_move("r1c3"); await idle(runner)
    runner.start_move("r0c0"); await idle(runner)
    runner.h.command = command
    away, closer = seen[:3], seen[3:]
    check("X, Y and Z are sent together, closer or away",
          all(sorted(a for a, _ in m) == ["x", "y", "z"] and all(p == m[0][1] for _, p in m)
              for m in (away, closer)) and len(seen) == 6, seen)


def square_wave_checks():
    from app.trackers import ChannelTracker
    t = ChannelTracker.from_dict({"name": "sq", "type": "square", "gates": [{"threshold": 100}],
                                  "wave": {"amplitude": 50, "offset": 100, "period_ms": 800, "duty_pct": 25}})
    import numpy as np
    blank = np.zeros((4, 4), np.uint8)
    res = [t.evaluate(blank, timestamp=i / 100) for i in range(800)]      # 8 s at 100 fps
    rise = [r.timestamp for r in res if r.edge_event == "rising"]
    check("a square wave tracker swings offset +/- amplitude", {r.intensity_a for r in res} == {50.0, 150.0})
    check("one rising edge a period, high for the duty", 9 <= len(rise) <= 10
          and all(abs(b - a - 0.8) < 0.011 for a, b in zip(rise, rise[1:]))
          and abs(sum(r.active for r in res) / len(res) - 0.25) < 0.02, rise)
    check("its settings survive a save", ChannelTracker.from_dict(t.as_dict()).as_dict()["wave"] == t.wave
          and t.as_dict()["type"] == "square")
    check("bad settings are refused", all(raises(ValueError, lambda w=w: ChannelTracker.from_dict(
        {"type": "square", "wave": w})) for w in ({"period_ms": 0}, {"duty_pct": 100}, {"noise": float("nan")})))


async def trigger_checks(td: Path):
    from types import SimpleNamespace
    rig, store, runner = make(td / "trig")
    store.define(GRID)
    problem = [None]
    runner.h.tracker_problem = lambda name: problem[0]
    rig.setpoints = [100.0, 200.0]

    async def frame(active, dt_ms=0.0, name="gate"):
        rig.t += dt_ms / 1000
        runner.on_tracker([SimpleNamespace(tracker_name=name, active=active, timestamp=rig.perf() / 1e9)])
        for _ in range(60):              # the edge, the move and the arrival
            await asyncio.sleep(0)

    req = {"cells": ["r0c0", "r0c1", "r0c2"], "script": "", "design": "trigger",
           "waits_ms": {"cell": 9999}, "trigger": {"tracker": "gate", "edge": "rising", "min_gap_ms": 45}}
    check("a trigger run needs a tracker", "tracker" in (raises(ga.GridError, lambda: runner.start_auto(
        {**req, "trigger": {}}, [])) or ""))
    problem[0] = "Tracker 'gate' is switched off"
    check("a tracker that is off is refused", "switched off" in (raises(
        ga.GridError, lambda: runner.start_auto(req, [])) or ""))
    problem[0] = None
    rig.events.clear()
    runner.start_auto(req, [])
    await frame(True)                    # oil already there: the baseline, not a trigger
    await frame(True, 50)
    check("it waits in the first cell, oil or not", runner.status()["cell"] == "r0c0"
          and runner.status()["trigger"]["waiting"], runner.status())
    await frame(False, 50)               # water
    await frame(True, 50, name="other")  # another tracker's business
    check("water does not move it, nor does another tracker", runner.status()["cell"] == "r0c0")
    await frame(True, 50)                # oil: go
    check("oil moves it to the adjacent cell", runner.status()["cell"] == "r0c1"
          and rig.pos["x"] == ga.cell_steps(store.grid, 0, 1)["x"], runner.status())
    await frame(False, 1); await frame(True, 1)
    check("flicker inside the min gap is ignored", runner.status()["cell"] == "r0c1")
    await frame(False, 50)
    rec = store.data["cells"]["r0c0"]["runs"][0]["trigger"]
    check("the times are measured, flicker left out", rec["plug_ms"] > 50 and rec["travel_ms"] > 0
          and abs(rec["spare_ms"] - (rec["plug_ms"] - rec["react_ms"] - rec["travel_ms"])) < 0.3, rec)
    await frame(True, 50)
    await frame(False, 50); await frame(True, 50)
    await idle(runner)
    entry = store.data["auto_runs"][-1]
    check("one plug per cell, then done", entry["status"] == "done" and entry["trigger_stats"]["fired"] == 3
          and all(store.is_done(k) for k in req["cells"]), entry)
    check("no pressure was touched, no wait added", not any(e[0] == "set_pressure" for e in rig.events)
          and rig.setpoints == [100.0, 200.0] and entry["waits_ms"]["cell"] == 0)

    # a plug while the stage is still moving, the delay, a script, Stop
    rig.lag = 0
    trig = ga.Trigger(ga.clean_trigger({"tracker": "g", "edge": "falling", "delay_ms": 20}),
                      asyncio.get_running_loop())
    trig.arm()
    trig.edge(False, 0, 1)
    trig.edge(True, 30_000_000, 1); trig.edge(False, 60_000_000, 1)
    trig.moved(25_000_000, 90_000_000)
    s = trig.summary()
    check("a plug during travel is missed, and the spare time is negative",
          s["missed"] == 1 and s["fired"] == 1 and s["worst_spare_ms"] == 30 + 20 - 90, s)
    for keep, want in ((True, [100.0, 200.0]), (False, [0.0, 0.0])):
        runner.start_auto({**req, "cells": ["r1c0"], "trigger": {**req["trigger"], "keep_pumps": keep}}, [])
        for _ in range(60):
            await asyncio.sleep(0)
        await runner.stop()
        check(f"Stop with keep pumps {keep}", rig.setpoints == want and not runner.busy, rig.setpoints)
    rig.setpoints = [100.0, 200.0]
    runner.start_auto({**req, "cells": ["r1c0"], "script": "plain", "trigger": {**req["trigger"], "delay_ms": 40}}, PLAIN)
    for _ in range(60):
        await asyncio.sleep(0)
    await frame(False); await frame(True, 50)
    await idle(runner)
    run = store.data["cells"]["r1c0"]["runs"][-1]
    late = (run["steps"][1]["t_ns"] - run["steps"][0]["t_ns"]) / 1e6
    check("the script runs on the trigger, after the delay", [q["cmd"] for q in run["steps"]][:2]
          == ["trigger", "set_pressure"] and late >= 40, run["steps"])
    runner.start_auto({**req, "cells": ["r1c1"]}, [])
    problem[0] = "Tracker 'gate' does not exist"
    while runner.busy:
        await asyncio.sleep(0.05)
    check("a tracker removed mid-run stops it", "does not exist" in runner.error, runner.error)


async def field_checks(td: Path):
    rig, store, runner = make(td / "field")
    store.define(GRID)
    ask = {"cells": ["r0c0", "r0c3"], "script": "plain", "y_um": {"base": 100, "d_col": 50}, "field": {"kv": 5}}
    check("kV/cm needs Gap c0", "Gap c0" in (raises(ga.GridError, lambda: runner.start_auto(ask, PLAIN)) or ""))
    store.define({**GRID, "gap_left_um": 400})
    check("and the kV", "enter the kV" in (raises(ga.GridError, lambda: runner.start_auto({**ask, "field": {"kv": 0}}, PLAIN)) or ""))
    check("a field of 0 or less is refused, and the cell named", "r0c3" in (raises(ga.GridError, lambda: runner.start_auto(
        {**ask, "y_um": {"base": 100, "d_col": -50}}, PLAIN)) or ""))
    p = runner.plan({**ask, "cell": "r0c0"}, PLAIN)
    check("5 kV at 100 kV/cm is 500 um: Y is 100 past a gap of 400",
          p["y_um"] == 100 and p["field_kv_cm"] == 100 and p["target_steps"]["y"] == round(50 + 100 / 0.62), p)
    runner.start_auto(ask, PLAIN)
    await idle(runner)
    run, entry = store.data["cells"]["r0c3"]["runs"][-1], store.data["auto_runs"][-1]
    check("the stage goes to that Y, and the run keeps the field", run["y_um"] == 200 - 400
          and rig.pos["y"] == round(50 - 200 / 0.62) and run["field_kv_cm"] == 250 and run["kv"] == 5, run)
    check("so does the run's entry", entry["field"] == {"kv": 5, "gap_um": 400, "ramp": {"base": 100, "d_col": 50, "d_row": 0}}
          and entry["y_um"] is None, entry)
    d = runner.lhs({**ask, "cells": [ga.cell_key(r, c) for r in range(3) for c in range(4)],
                    "lhs": {"y_um": {"vary": True, "min": 50, "max": 250}, "seed": 1}}, PLAIN)
    es = sorted(q["field_kv_cm"] for q in d["points"])
    check("LHS spreads the field, one point in each stratum", d["varied"] == ["field_kv_cm"]
          and all(50 + i * 200 / 12 <= e <= 50 + (i + 1) * 200 / 12 for i, e in enumerate(es))
          and all(abs(5e4 / q["field_kv_cm"] - 400 - q["y_um"]) < 1e-6 for q in d["points"]), es)
    check("microns still work as before", runner.plan({**ask, "field": None, "cell": "r0c3"}, PLAIN)["y_um"] == 250)


async def workspace_marker_checks(td: Path):
    poly = ga.workspace_polygon({"1": {"x": 0, "z": 0}, "2": {"x": 1000, "z": 2000}})
    check("two corners make a box", len(poly) == 4 and ga.in_workspace(poly, 1, 1999)
          and not ga.in_workspace(poly, 1100, 5), poly)
    quad = ga.workspace_polygon({"1": {"x": 0, "z": 0}, "2": {"x": 1000, "z": 1100},
                                 "3": {"x": 1100, "z": 100}, "4": {"x": -100, "z": 1000}})
    check("four corners in any order make their own shape", len(quad) == 4
          and ga.in_workspace(quad, 500, 500) and not ga.in_workspace(quad, 1050, 1050), quad)
    check("on the edge is inside; no workspace holds everything",
          ga.in_workspace(poly, 1000, 2000) and ga.in_workspace([], 1e9, 0))
    three = {"1": {"x": 38710, "z": -16129}, "2": {"x": 38710, "z": -31629}, "3": {"x": 6210, "z": -31629}}
    full = ga.complete_corners(three)
    check("three corners give the fourth", full["4"] == {"x": 6210, "z": -16129, "auto": True}, full)
    check("in whichever order they were marked", all(ga.complete_corners(dict(zip("143", p)))["2"]["auto"]
          and sorted(ga.workspace_polygon(ga.complete_corners(dict(zip("143", p))))) == sorted(ga.workspace_polygon(full))
          for p in __import__("itertools").permutations(three.values())))
    moved = ga.complete_corners({**full, "3": {"x": 7210, "z": -31629}})
    check("it follows when one is marked again; marked by hand it stays",
          moved["4"]["x"] == 7210 and ga.complete_corners({**full, "4": {"x": 1, "z": 2}})["4"] == {"x": 1, "z": 2}, moved)
    for dx in (1, -1):
        for dz in (1, -1):
            g = ga.clean_grid(ga.center_in(ga.workspace_polygon(full), {
                "rows": 5, "cols": 10, "dir_x": dx, "dir_z": dz, "um_per_step": 0.62}, -70))
            a, b = ga.cell_steps(g, 0, 0), ga.cell_steps(g, 4, 9)
            check(f"the array is centered (dir {dx}, {dz}), origin at the bottom left", abs(a["x"] + b["x"] - 44920) <= 2
                  and abs(a["z"] + b["z"] + 47758) <= 2 and g["origin_steps"]["y"] == -70 and g["centered"]
                  and g["workspace_origin_steps"] == {"x": 6210 if dx > 0 else 38710, "z": -16129}, g)
    _, st, _ = make(td / "center")
    for n, c in three.items():
        st.set_workspace(n, c)
    raw = {"rows": 5, "cols": 10, "dir_x": 1, "dir_z": -1, "um_per_step": 0.62}
    o = st.define(raw, center_y=5)["origin_steps"]
    o2 = st.define({**raw, "cols": 12}, center_y=9)["origin_steps"]
    check("applied again, it is centered again", o2["x"] < o["x"] and o2["y"] == 9, (o, o2))
    st.cell(0, 0)["runs"].append({"status": "done"})
    kept = st.define({**raw, "cols": 14}, center_y=5)
    check("with runs it grows in place, nothing asked", kept["origin_steps"] == o2 and not kept["centered"]
          and kept["workspace_origin_steps"], kept)
    check("a change that moves the runs still asks", "NEEDS_CONFIRM" in (raises(
        ga.GridError, lambda: st.define({**raw, "pitch_x_um": 700}, center_y=5)) or ""))

    rig, store, runner = make(td / "ws")
    store.define(GRID)
    for n, (x, z) in {"1": (1000, -200), "2": (-1000, 800)}.items():
        store.set_workspace(n, {"x": x, "y": 0, "z": z})
    req = {"cells": ["r0c0", "r0c3"], "script": "plain"}
    msg = raises(ga.GridError, lambda: runner.start_auto(req, PLAIN))
    check("a cell outside the workspace asks first", msg and "NEEDS_CONFIRM: 1 cell(s) are outside" in msg, msg)
    m = {"offset_um": 200, "length_um": 400, "channel": 1, "pressure": 5}
    check("so does a marker", "outside" in (raises(ga.GridError, lambda: runner.start_markers({"settings": m})) or ""))
    store.reset()
    check("the workspace outlives Reset grid", len(store.data["workspace"]["corners"]) == 2
          and len(ga.GridStore().load(str(td / "ws"))["workspace"]["corners"]) == 2)
    store.set_workspace(None, None)

    fill = ga.marker_paths_um(GRID, 100, 300, 100, 25)
    check("thickness grows outward only: never closer than the offset",
          all(max(u - 1860, v - 620) >= 100 for u, v in fill["d"])
          and max(u for u, v in fill["d"]) == 1960 + 100, fill["d"])
    check("every stroke of an L is along an axis, and there are 5 lines",
          len(fill["d"]) == 15 and all(a[0] == b[0] or a[1] == b[1] for a, b in zip(fill["d"], fill["d"][1:])))
    check("the triangle stays clear of the corner cell", all(abs(u + v) >= 49 for u, v in fill["a"] if u < 0 and v < 0)
          and len(fill["a"]) > len(fill["d"]), fill["a"])
    check("too fine a hatch is refused", raises(ga.GridError, lambda: ga.clean_markers(
        {"pressure": 1, "thickness_um": 100, "hatch_um": 0.01})) is not None)
    store.define(GRID)
    rig.events.clear()
    runner.start_markers({"settings": {**m, "thickness_um": 60, "hatch_um": 30, "speed_um_s": 62}, "corners": ["d"]})
    await idle(runner)
    ev = [(n, v.get("speed", v.get("distance", v.get("pressure")))) for n, v in rig.events
          if n in ("set_stage", "set_pressure", "move_abs")]
    on, off = ev.index(("set_pressure", 5.0)), len(ev) - 1 - ev[::-1].index(("set_pressure", 0.0))
    check("slow while spraying, stage speed before and after",
          ("set_stage", 100) in ev[:on] and ev.index(("set_stage", 100)) > 2
          and ev[off + 1:] == [("set_stage", 1000), ("set_stage", 1000)] and not runner.error, (ev, runner.error))


async def text_checks(td: Path):
    from app.oneoffs.strokefont import FONT
    box = lambda paths: ga._bounds(paths)
    s = ga.clean_text({"height_um": 2000, "thickness_um": 200, "hatch_um": 50})
    paths = ga.text_paths_um(s)
    x0, x1, y0, y1 = box(paths)
    check("Texas by default: one path per stroke, as high as asked, about its middle",
          s["text"] == "Texas" and len(paths) == 8 and abs(y1 - y0 - 2000) < 1
          and abs(x0 + x1) < 1 and abs(y0 + y1) < 1 and x1 - x0 > 4 * (y1 - y0) * 0.9, (x0, x1, y0, y1))
    check("every letter comes out that high, at any thickness", all(
        abs(box(ga.text_paths_um({**s, "text": c, "height_um": 1000, "thickness_um": th}))[3] * 2 - 1000) < 1
        for c in FONT if c not in " -" for th in (0, 60, 250)))
    bar = ga.thicken([(0.0, 0.0), (100.0, 0.0)], 20, 10)
    check("a thick line: copies side by side, unbroken",
          bar == [(0, -10), (100, -10), (100, 0), (0, 0), (0, 10), (100, 10)], bar)
    check("too thick, no height, no text and unknown letters are refused", all(
        raises(ga.GridError, lambda q=q: ga.clean_text({**s, **q}))
        for q in ({"thickness_um": 600}, {"height_um": 0}, {"text": "  "}, {"text": "café"}, {"hatch_um": 0})))

    rig, store, runner = make(td / "text")
    req = {"text": "Tx", "height_um": 400, "thickness_um": 40, "hatch_um": 20,
           "settings": {"channel": 2, "pressure": 300, "y_um": 62, "speed_um_s": 62}}
    check("no workspace: refused", "workspace" in (raises(ga.GridError, lambda: runner.start_text(req, 0.62)) or ""))
    for n, (x, z) in {"1": (0, 0), "2": (4000, 0), "3": (4000, -2000)}.items():
        store.set_workspace(n, {"x": x, "y": 0, "z": z})
    check("no pressure: refused", "Pressure" in (raises(ga.GridError, lambda: runner.start_text(
        {**req, "settings": {}}, 0.62)) or ""))
    plan = runner.plan_text(req, 0.62)
    xs, zs = ([q[i] for p in plan["paths"] for q in p] for i in (0, 1))
    stem, top = plan["paths"][0], plan["paths"][1]
    check("it is in the middle of the workspace, upright (up is -Z), T before x (right is +X)",
          abs(min(xs) + max(xs) - 4000) <= 2 and abs(min(zs) + max(zs) + 2000) <= 2
          and max(q[1] for q in top) < max(q[1] for q in stem) - 500
          and min(q[0] for p in plan["paths"][2:] for q in p) > max(q[0] for q in stem)
          and not plan["outside"] and abs(plan["height_um"] - 400) < 2, plan)

    rig.setpoints = [0.0, 40.0]
    rig.pos["y"] = rig.target["y"] = 7.0
    speeds, real = [], rig.command

    def spy(cmd):                           # the speeds each move is made at
        real(cmd)
        if "move_abs" in cmd:
            speeds.append((cmd["move_abs"]["axis"], cmd["move_abs"]["distance"], rig.settings[cmd["move_abs"]["axis"]]["speed"]))
    runner.h.command = spy
    runner.start_text(req, 0.62)
    await idle(runner)
    rec = store.data["texts"][0]
    press = [v["pressure"] for n, v in rig.events if n == "set_pressure"]
    check("each stroke: pump on, along it, pump back", press == [300.0, 40.0] * 4 and not runner.error
          and rec["status"] == "done" and all(k["done"] for k in rec["strokes"]), (press, runner.error))
    check("at the Y the stage was at, plus Y", {v["distance"] for n, v in rig.events
          if n == "move_abs" and v["axis"] == "y"} == {107.0})
    check("the stage's own speed and acceleration come back",
          all(rig.settings[a] == {"speed": 1000, "accel": 500} for a in "xyz"), rig.settings)
    diag, pair = rec["strokes"][2]["path_steps"][:2], None
    want = {a: abs(diag[1][a] - diag[0][a]) for a in "xz"}
    for (a, x, sx), (b, z, sz) in zip(speeds, speeds[1:]):
        if (a, b) == ("x", "z") and (x, z) == (diag[1]["x"], diag[1]["z"]):
            pair = (sx, sz)
    check("a slanted line is straight: both axes take as long, 100 steps/s along it",
          pair and abs(want["x"] / pair[0] - want["z"] / pair[1]) < 0.1 * want["x"] / pair[0]
          and abs((pair[0] ** 2 + pair[1] ** 2) ** 0.5 - 100) < 2, (want, pair))
    check("again: it asks", "already sprayed" in (raises(ga.GridError, lambda: runner.start_text(req, 0.62)) or ""))
    check("too big: it asks", "outside" in (raises(ga.GridError, lambda: runner.start_text(
        {**req, "height_um": 4000}, 0.62)) or ""))
    store.define({"rows": 3, "cols": 3, "dir_x": -1, "dir_z": -1, "pitch_x_um": 200, "pitch_z_um": 200,
                  "um_per_step": 0.62}, center_y=-50)
    store.cell(1, 1)["runs"].append({"status": "done"})
    check("over cells with runs: it asks", "1 cell(s) under it" in (raises(
        ga.GridError, lambda: runner.start_text(req, 0.62)) or ""))
    check("the same place and way round whichever way the columns go",
          runner.plan_text(req, 0.62)["paths"] == plan["paths"])

    rig.events.clear()
    rig.hold = False
    runner.start_text({**req, "confirm_rerun": True}, 0.62)
    while not any(n == "set_pressure" for n, _ in rig.events):
        await asyncio.sleep(0)
    await runner.stop()
    rec = store.data["texts"][1]
    check("with a grid, Y is from the origin's", ("move_abs", 50.0) in [
        (n, v["distance"]) for n, v in rig.events if n == "move_abs" and v["axis"] == "y"])
    check("Stop: pumps to 0, the rest not sprayed, speeds back", rig.setpoints == [0.0, 0.0]
          and rec["status"] == "stopped" and not all(k["done"] for k in rec["strokes"])
          and rig.settings["x"] == {"speed": 1000, "accel": 500}, (rig.setpoints, rec["status"], rig.settings))
    check("it is in grid_data.json", len(ga.GridStore().load(str(td / "text"))["texts"]) == 2)


async def image_checks(td: Path):
    raw = {"name": "x.json", "width_um": 400, "height_um": 200, "pulse_ms": 200, "delay_ms": 100,
           "spots": [[0, 0, 2], [400, 0, 0], [400, 200, 1]]}
    s = ga.clean_image(raw)
    check("image: 0-pulse spots dropped, settings kept", s["spots"] == [(0, 0, 2), (400, 200, 1)]
          and s["pulse_ms"] == 200 and s["delay_ms"] == 100, s)
    check("image: bad spots, no pulse width, nothing to spray are refused", all(
        raises(ga.GridError, lambda q=q: ga.clean_image({**raw, **q}))
        for q in ({"spots": [[0, 0, 1.5]]}, {"spots": [[0, 0, -1]]}, {"spots": [[0, "a", 1]]},
                  {"pulse_ms": 0}, {"spots": [[1, 1, 0]]}, {"spots": []})))
    pts = [{"x": 0, "z": 0, "k": 2}, {"x": 1000, "z": 0, "k": 1}]
    want = 3 * 0.3 + 2 * ga.SPOT_OVERHEAD_S + 2 * (1000 / 500) ** 0.5    # too short for full speed: a triangle
    check("image time: pulses, waits and a move", abs(ga.image_time_s(
        pts, s, {"x": {"speed": 1000, "accel": 500}}) - want) < 1e-9, ga.image_time_s(pts, s, {}))

    rig, store, runner = make(td / "image")
    req = {**raw, "settings": {"channel": 2, "pressure": 300, "y_um": 62}}
    for n, (x, z) in {"1": (0, 0), "2": (4000, 0), "3": (4000, -2000)}.items():
        store.set_workspace(n, {"x": x, "y": 0, "z": z})
    plan = runner.plan_image(req, 0.62)
    check("image: its box in the middle of the workspace, right is +X, down is +Z",
          plan["spots"] == [[2000 - 323, -1000 - 161, 2], [2000 + 323, -1000 + 161, 1]]
          and plan["pulses"] == 3 and not plan["outside"] and not plan["tilt"], plan)
    rig.setpoints = [0.0, 40.0]
    rig.pos["y"] = rig.target["y"] = 7.0
    runner.start_image(req, 0.62)
    await idle(runner)
    rec = store.data["images"][0]
    press = [v["pressure"] for n, v in rig.events if n == "set_pressure"]
    check("image: each pulse pump on, back to its setpoint", press == [300.0, 40.0] * 3
          and rec["status"] == "done" and rec["done"] == 2 and len(rec["pulses_ns"]) == 3
          and [q[0] for q in rec["pulses_ns"]] == [0, 0, 1] and not runner.error, (press, runner.error))
    check("image: at the Y the stage was at, plus Y", {v["distance"] for n, v in rig.events
          if n == "move_abs" and v["axis"] == "y"} == {107.0})
    check("image: again, it asks", "already sprayed" in (raises(ga.GridError, lambda: runner.start_image(req, 0.62)) or ""))
    store.define({"rows": 3, "cols": 3, "dir_x": 1, "dir_z": -1, "pitch_x_um": 620, "pitch_z_um": 200,
                  "um_per_step": 0.62, "gap_left_um": 400, "gap_right_um": 300}, center_y=-50)
    rig.events.clear()
    runner.start_image({**req, "confirm_rerun": True}, 0.62)
    await idle(runner)
    ys = [v["distance"] for n, v in rig.events if n == "move_abs" and v["axis"] == "y"]
    g = store.grid
    tilt = [round(g["origin_steps"]["y"] + 100 + ga.tilt_um(g, (x - g["origin_steps"]["x"]) * 0.62) / 0.62)
            for x, _, _ in plan["spots"]]
    check("image: with a grid, Y from the origin's and tilted along X", ys == tilt and ys[0] != ys[1], (ys, tilt))
    check("image: it is in grid_data.json", len(ga.GridStore().load(str(td / "image"))["images"]) == 2)
    rec = store.data["images"][-1]
    rec.update(status="stopped", done=1)            # as if Stop came on the second spot
    rig.events.clear()
    check("image: a stopped spray can be resumed", runner.status()["image_resume"] == {
        "name": rec["name"], "done": 1, "spots": 2}, runner.status()["image_resume"])
    runner.start_image({"resume": True}, 0.62)
    await idle(runner)
    press = [v["pressure"] for n, v in rig.events if n == "set_pressure"]
    ry = [v["distance"] for n, v in rig.events if n == "move_abs" and v["axis"] == "y"]
    check("image: Resume sprays only the spots left, at the same Y, in the same record",
          press == [300.0, 40.0] and ry == ys[1:] and rec["status"] == "done" and rec["done"] == 2
          and rec["resumes"][0]["done"] == 1 and len(store.data["images"]) == 2, (press, ry, rec["status"]))
    check("image: nothing left to resume", runner.status()["image_resume"] is None
          and "No stopped image" in (raises(ga.GridError, lambda: runner.start_image({"resume": True}, 0.62)) or ""))


ARRAY_RAW = {"rows": 10, "cols": 10, "pitch_x_um": 750, "pitch_z_um": 750, "dir_x": 1, "dir_z": -1,
             "um_per_step": 0.62}
ARRAY_GEO = {"offset_um": 1000, "length_um": 1000, "thickness_um": 200, "hatch_um": 50}
ARRAY_LAYOUT = {"count": 3, "margin_um": 1000, "spacing_um": 2000}
MARKS = {**ARRAY_GEO, "channel": 1, "pressure": 400, "speed_um_s": 500}


def arrays_layout_checks(td: Path):
    rig, store, runner = make(td / "arrays")
    for n, c in {"1": (0, 0), "3": (60000, -20000)}.items():
        store.set_workspace(n, {"x": c[0], "z": c[1]})
    poly = ga.workspace_polygon(store.data["workspace"]["corners"])
    store.make_arrays(ARRAY_RAW, ARRAY_LAYOUT, ARRAY_GEO, 77, (250, 300))
    views = [store.array_view(k) for k in range(3)]
    boxes = []
    for v in views:
        g = v["grid"]
        u0, u1, v0, v1 = ga.footprint_um(g, ARRAY_GEO)
        xs = sorted(ga.to_steps(g, u, 0)["x"] for u in (u0, u1))
        zs = sorted(ga.to_steps(g, 0, w)["z"] for w in (v0, v1))
        boxes.append((xs, zs))
        paths = runner._marker_paths(g, ga.clean_markers(MARKS))
        check("each array's markers are inside the workspace",
              not store.outside([q for p in paths.values() for q in p]), g["origin_steps"])
    gaps = [(boxes[i + 1][0][0] - boxes[i][0][1]) * 0.62 for i in range(2)]
    check("three arrays, first on the left, spacing apart", store.n_arrays() == 3
          and all(abs(d - 2000) < 2 for d in gaps), gaps)
    edge = (boxes[0][0][0] * 0.62, (60000 - boxes[2][0][1]) * 0.62)
    check("the group is in the middle, past the margin", abs(edge[0] - edge[1]) < 2 and edge[0] >= 1000, edge)
    check("at the Y given, side by side in Z", all(v["grid"]["origin_steps"]["y"] == 77
          and boxes[0][1] == b[1] for v, b in zip(views, boxes)), boxes)
    g0, g2 = views[0]["grid"], views[2]["grid"]
    check("the gaps typed at the workspace edges become each array's own",
          250 < g0["gap_left_um"] < g0["gap_right_um"] < g2["gap_left_um"] < g2["gap_right_um"] < 300, (g0, g2))
    too = raises(ga.GridError, lambda: store.make_arrays(ARRAY_RAW, {**ARRAY_LAYOUT, "count": 4}, ARRAY_GEO, 0))
    check("arrays that do not fit are refused, with the sizes", too and "workspace is 37.2 x 12.4 mm" in too, too)
    flipped = ga.lay_out(poly, {**ARRAY_RAW, "dir_x": -1}, ga.clean_layout(ARRAY_LAYOUT), ARRAY_GEO, 0)
    check("with -X columns the first array is still the one drawn left (largest X)",
          flipped[0]["origin_steps"]["x"] > flipped[2]["origin_steps"]["x"])
    check("Apply grid is refused while arrays are laid out",
          "Arrays are laid out" in (raises(ga.GridError, lambda: store.define(ARRAY_RAW)) or ""))

    store.cell(0, 0)["runs"].append({"status": "done"})
    store.select_array(1)
    check("each array has its own cells", store.grid == views[1]["grid"] and not store.data["cells"]
          and store.data["arrays"]["parked"][0]["cells"]["r0c0"], store.data["arrays"]["active"])
    again = ga.GridStore()
    again.load(str(td / "arrays"))
    check("the active array is kept in the file", again.data["arrays"]["active"] == 1
          and again.grid == store.grid)
    check("a bad array number is refused", raises(ga.GridError, lambda: store.select_array(3)))
    check("laying out again over runs asks first", "NEEDS_CONFIRM" in (raises(
        ga.GridError, lambda: store.make_arrays(ARRAY_RAW, ARRAY_LAYOUT, ARRAY_GEO, 0)) or ""))
    store.make_arrays(ARRAY_RAW, ARRAY_LAYOUT, ARRAY_GEO, 77, confirm=True)
    check("confirmed, the old file is kept and the arrays start clean",
          not store.recorded() and list((td / "arrays").glob("grid_data_*.json")))

    g = views[0]["grid"]
    check("nearest markers: first cell a, last cell d", ga.nearest_marker(g, 0, 0, 1000) == "a"
          and ga.nearest_marker(g, 9, 9, 1000) == "d" and ga.nearest_marker(g, 9, 0, 1000) == "c")
    end = ga.marker_vertex_um(g, "a", 1000)
    check("from a corner cell: straight to its marker", ga.route_um(g, 0, 0, end) == [end])
    way = ga.route_um(g, 0, 3, end)
    check("from mid-edge: out of the array first, then along it", way == [(2250, -1000), end], way)
    check("from inside the array: refused", raises(ga.GridError, lambda: ga.route_um(g, 4, 4, end)))
    return rig, store, runner


async def arrays_run_checks(rig, store, runner):
    from types import SimpleNamespace
    store.select_array(2)
    runner.start_markers({"settings": MARKS})
    await idle(runner)
    done = [all(store.array_view(k)["markers"]["corners"].get(c, {}).get("done") for c in "abcd")
            for k in range(3)]
    check("Spray markers does every array, and the active one is active again",
          all(done) and store.data["arrays"]["active"] == 2 and runner.done == 12, (done, runner.status()))
    check("a marker sprayed again on its own is the active array's alone",
          "already sprayed" in (raises(ga.GridError, lambda: runner.start_markers(
              {"settings": MARKS, "corners": ["a"]})) or ""))
    check("other marker sizes than laid out ask first", "laid out for other marker sizes" in (raises(
        ga.GridError, lambda: runner.start_markers({"settings": {**MARKS, "offset_um": 500}, "corners": ["b"],
                                                    "confirm_rerun": False})) or ""))

    async def frame(active, dt_ms=50.0):
        rig.t += dt_ms / 1000
        runner.on_tracker([SimpleNamespace(tracker_name="gate", active=active, timestamp=rig.perf() / 1e9)])
        for _ in range(80):
            await asyncio.sleep(0)

    store.select_array(1)
    g = store.grid
    req = {"cells": ["r0c0", "r0c1", "r0c2"], "script": "", "design": "trigger", "split": True,
           "dumps": True, "markers": MARKS, "y_um": {"base": 10},
           "trigger": {"tracker": "gate", "edge": "falling", "min_gap_ms": 20}}
    d = runner.plan_dumps(req, [])
    check("start at the marker by the first cell, end by the last (out of the array first)",
          d["start"]["corner"] == "a" and d["end"]["corner"] == "a" and d["start"]["via"] == []
          and d["end"]["via"] == [ga.to_steps(g, 1500, -1000)], d)
    runner.start_move_dump(req, [], "start")
    await idle(runner)
    check("Go to start puts the stage on the start point at the cells' Y",
          rig.pos == {a: float(v) for a, v in d["start"]["target_steps"].items()}
          and d["start"]["target_steps"]["y"] > g["origin_steps"]["y"], (rig.pos, d["start"]))
    ramp = {**{k: v for k, v in req.items() if k not in ("trigger", "dumps")}, "design": "ramp"}
    runner.start_move_dump(ramp, [], "end")
    await idle(runner)
    check("a ramp run has the same start and end: Go to end",
          runner.plan_dumps(ramp, []) == d and rig.pos == {a: float(v) for a, v in d["end"]["target_steps"].items()}, rig.pos)
    runner.start_move_dump(req, [], "start")
    await idle(runner)
    rig.events.clear()
    run_id = runner.start_auto(req, [])
    await frame(True); await frame(True)  # water: the baseline, once the run is up
    check("it waits on the start point", runner.status()["cell"] == "start_a" and not any(
        e[0] == "open" for e in rig.events), runner.status())
    await frame(False)                   # plug at the start: to the first cell
    check("the start's plug sends it to the first cell", runner.status()["cell"] == "r0c0")
    for _ in range(3):
        await frame(True); await frame(False)
    check("after the last cell's plug it goes to the end point", runner.status()["cell"] == "end_a"
          and rig.pos == {a: float(v) for a, v in d["end"]["target_steps"].items()}, (runner.status(), rig.pos))
    check("and waits for the water to close the last clip", runner.busy)
    await frame(True)
    await idle(runner)
    entry = store.data["auto_runs"][-1]
    clips = [e for e in rig.events if e[0] in ("open", "handover", "close")]
    check("one recording cut where the water comes back: open, hand over twice, close",
          [e[0] for e in clips] == ["open", "handover", "open", "handover", "open", "close"]
          and [e[1] for e in clips if e[0] == "open"] == ["r0c0", "r0c1", "r0c2"], clips)
    runs = [store.data["cells"][k]["runs"][-1] for k in req["cells"]]
    check("each clip's edges are kept: it starts where the last ended", all(
        a["clip_end_edge_ns"] == b["clip_start_edge_ns"] for a, b in zip(runs, runs[1:]))
          and clips[-1][1]["end_edge_frame_ns"] == runs[-1]["clip_end_edge_ns"], runs)
    notes = [e[1] for e in rig.events if e[0] == "note"]
    check("every edge is in the record and in the clips", len(entry["trigger_edges"]) == 8
          and len(notes) == 8 and notes[0]["type"] == "trigger_edge", (entry["trigger_edges"], notes))
    check("the run is the array's, sliced, done", run_id.endswith("_a2") and entry["array"] == 1
          and entry["sliced_recording"] and entry["status"] == "done"
          and entry["dumps"]["start"]["trigger"]["t_frame_ns"], entry)

    rig.events.clear()
    runner.start_auto({**req, "cells": ["r1c0", "r1c1"], "dumps": False}, [])
    await frame(True); await frame(True)
    check("without a start point the first clip opens on arrival",
          [e for e in rig.events if e[0] == "open"] == [("open", "r1c0")], rig.events)
    await frame(False); await frame(True); await frame(False)
    check("no end point: the stage stays on the last cell", runner.status()["cell"] == "r1c1" and runner.busy)
    await frame(True)
    await idle(runner)
    check("and the last clip closes on the water", [e[0] for e in rig.events if e[0] in ("open", "handover", "close")]
          == ["open", "handover", "open", "close"] and not runner.busy, rig.events)


async def clip_handover_checks(td: Path):
    """The real ClipSession, with a fake encoder: opening the next clip hands
    over from the one open without shutting the gate between them."""
    from types import SimpleNamespace
    from app import cliprec
    from app.state import state
    events = []
    saver = lambda: SimpleNamespace(stop=lambda: None, stats=lambda: {"written": 0},
                                    write_sidecars=lambda folder: None, write_frame=lambda p, n: True)
    logger = lambda: SimpleNamespace(on_command=events.append, on_frame=lambda *a, **k: None,
                                     close=lambda summary=None: None)

    def build(folder):
        folder.mkdir(parents=True)
        return cliprec.Clip(folder, saver(), logger(), lambda f, s: f)
    session = cliprec.ClipSession(td / "handover", build)
    await session.arm()
    saved = []
    session.open("r0c0", saved.append, {"start_edge_frame_ns": 1})
    first = state.rec_clip
    await session.arm()
    session.note({"type": "trigger_edge"})
    session.open("r0c1", saved.append, {"start_edge_frame_ns": 2}, {"end_edge_frame_ns": 2})
    check("the next clip takes the gate straight from the last", state.rec_clip is not None
          and state.rec_clip is not first and first.meta["end_edge_frame_ns"] == 2)
    session.close({"end_edge_frame_ns": 3})
    await session.finish()
    metas = [json.loads(p.read_text()) for p in sorted((td / "handover").glob("*/clip.json"))]
    check("each clip.json has where it was cut", [(m["cell"], m["start_edge_frame_ns"], m["end_edge_frame_ns"])
          for m in metas] == [("r0c0", 1, 2), ("r0c1", 2, 3)] and len(saved) == 2, metas)
    check("trigger edges go into the open clip's events", {"type": "trigger_edge"} in events)


async def main():
    with tempfile.TemporaryDirectory() as td:
        await clip_handover_checks(Path(td))
        await arrays_run_checks(*arrays_layout_checks(Path(td)))
        square_wave_checks()
        await trigger_checks(Path(td))
        await workspace_marker_checks(Path(td))
        await field_checks(Path(td))
        await text_checks(Path(td))
        await image_checks(Path(td))
    await tilt_checks(Path(tempfile.mkdtemp()))
    await move_unit_checks()
    with tempfile.TemporaryDirectory() as td:
        rig, store, runner = await runner_checks(Path(td))
        await stop_checks(Path(td), rig, store, runner)
        await npv_lhs_checks(Path(td))

asyncio.run(main())

print()
if fails:
    print(f"{len(fails)} FAILED: " + "; ".join(fails))
    sys.exit(1)
print("oneoffs_grid_check: ok")
