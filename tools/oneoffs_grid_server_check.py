#!/usr/bin/env python3
"""Array-wise (hybrid) against a running server, through its HTTP API.

It moves the stage and sets pressures, so it REFUSES to run when a stage or
pumps are connected. Start a server with no hardware, then:

    python tools/oneoffs_grid_server_check.py [base_url]

It writes into a temporary folder and removes its own zz_ scripts afterwards.
"""
import json
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = next((a for a in sys.argv[1:] if a.startswith("http")), "http://127.0.0.1:8765")
fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        fails.append(name)


def api(method, path, body=None, expect=200):
    """-> parsed JSON on `expect`; the error detail (a str) on any other status."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, method=method, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            out = json.loads(r.read().decode() or "{}")
            return out if r.status == expect else f"unexpected {r.status}"
    except urllib.error.HTTPError as e:
        detail = json.loads(e.read().decode() or "{}").get("detail", "")
        return detail if e.code == expect else f"unexpected {e.code}: {detail}"


def wait_idle(timeout=60.0):
    end = time.time() + timeout
    while time.time() < end:
        s = api("GET", "/api/oneoffs/grid/status")
        if not s["busy"]:
            return s
        time.sleep(0.05)
    raise SystemExit("the grid job never finished")


devices = api("GET", "/api/state")["devices"]
if devices["stage"] != "unavailable" or devices["pumps"] != "unavailable":
    raise SystemExit(f"Hardware is connected ({devices}); this check drives the stage and pumps. Not running.")

TMPL = [{"set_pressure": {"channel": 2, "pressure": "$P"}}, {"wait": "$T"},
        {"zero_pressure": {"channel": 2}}]
PLAIN = [{"set_pressure": {"channel": 2, "pressure": 600}}, {"wait": 120},
         {"zero_pressure": {"channel": 2}}]
SCRIPTS = {"zz_grid_tmpl": TMPL, "zz_grid_plain": PLAIN}
cal_before = api("GET", "/api/stage/calibration")["um_per_step"]
work = Path(tempfile.mkdtemp(prefix="gridcheck_"))

try:
    # ── phase 1: script variables ───────────────────────────────
    for name, body in SCRIPTS.items():
        check(f"save {name}", api("PUT", f"/api/scripts/{name}", {"commands": body}) == {"ok": True})
    listed = {s["name"]: s["vars"] for s in api("GET", "/api/scripts")["scripts"]}
    check("the list names a template's variables",
          listed["zz_grid_tmpl"] == ["P", "T"] and listed["zz_grid_plain"] == [], listed)
    check("a template loads back with its variables",
          api("GET", "/api/scripts/zz_grid_tmpl")["script"] == TMPL)
    check("Run refuses a template",
          "variables (P, T)" in api("POST", "/api/scripts/zz_grid_tmpl/run", expect=400))
    check("a variable where a choice goes is refused on save",
          "cannot be a variable" in api("PUT", "/api/scripts/zz_grid_bad", {"commands": [
              {"move_abs": {"axis": "$A", "distance": 1}}]}, expect=400))
    check("the console refuses an unbound variable",
          "no value" in api("POST", "/api/console/command",
                            {"input": '{"wait": "$T"}'}, expect=400))

    # ── phase 2: stage calibration ──────────────────────────────
    check("um/step is set and read back",
          api("POST", "/api/stage/calibration", {"um_per_step": 0.5}) == {"um_per_step": 0.5}
          and api("GET", "/api/stage/calibration") == {"um_per_step": 0.5})
    check("a bad um/step is refused",
          all(isinstance(api("POST", "/api/stage/calibration", {"um_per_step": v}, expect=400), str)
              and "unexpected" not in api("POST", "/api/stage/calibration", {"um_per_step": v}, expect=400)
              for v in (0, -1, "x")))

    # ── phase 3: the grid, Move to, a manual run ────────────────
    d = api("POST", "/api/oneoffs/grid/load", {"folder": str(work)})
    check("a new folder loads with no grid", d["data"]["grid"] is None and d["folder"] == str(work), d)
    for axis, value in (("x", 1000), ("y", 50), ("z", -200)):
        api("POST", f"/api/stage/move_abs?axis={axis}&value={value}")
    GRID = {"dir_x": -1, "dir_z": 1, "pitch_x_um": 500, "pitch_z_um": 250, "rows": 3, "cols": 4}
    d = api("POST", "/api/oneoffs/grid/define", {"grid": GRID, "origin": "here"})
    g = d["data"]["grid"]
    check("Set origin takes the stage position; the calibration comes from the Stage tab",
          g["origin_steps"] == {"x": 1000, "y": 50, "z": -200} and g["um_per_step"] == 0.5, g)
    check("grid_data.json is in the folder", (work / "grid_data.json").is_file())
    run_req = {"cell": "r1c2", "script": "zz_grid_plain"}
    check("a manual run needs the stage at the cell",
          "Move to it first" in api("POST", "/api/oneoffs/grid/run", run_req, expect=400))
    api("POST", "/api/oneoffs/grid/move", {"cell": "r1c2"})
    pos = wait_idle()["position"]
    check("Move to: 500 um at 0.5 um/step is 1000 steps a column, toward -X",
          pos == {"x": -1000, "y": 50, "z": 300}, pos)
    check("a template is refused in manual",
          "automatic" in api("POST", "/api/oneoffs/grid/run", {**run_req, "script": "zz_grid_tmpl"}, expect=400))
    t0 = time.time()
    check("Run Script starts", api("POST", "/api/oneoffs/grid/run", run_req) == {"ok": True})
    wait_idle()
    run = api("GET", "/api/oneoffs/grid/data")["data"]["cells"]["r1c2"]["runs"][0]
    rows = [(s["cmd"], s["target"], s["value"]) for s in run["steps"]]
    check("the cell shows what the script did, waits included",
          rows == [("set_pressure", 2, 600.0), ("wait", None, 120.0), ("zero_pressure", 2, 0.0)], rows)
    waited = (run["steps"][2]["t_ns"] - run["steps"][1]["t_ns"]) / 1e6
    check("the times are real: the 120 ms wait took about that", 115 <= waited < 250, waited)
    wall = run["clock"]["unix_time"] + (run["t_start_ns"] - run["clock"]["perf_counter_ns"]) / 1e9
    check("the clock pair turns t_ns into wall time", t0 - 1 < wall < time.time() + 1, wall - t0)
    check("with no pumps the orders are marked not sent",
          [s.get("sent") for s in run["steps"]] == [False, None, False], run["steps"])
    check("a done cell asks before a re-run",
          api("POST", "/api/oneoffs/grid/run", run_req, expect=409).startswith("NEEDS_CONFIRM"))
    api("POST", "/api/oneoffs/grid/run", {**run_req, "confirm_rerun": True})
    wait_idle()
    on_disk = json.loads((work / "grid_data.json").read_text())
    check("the re-run is appended on disk", len(on_disk["cells"]["r1c2"]["runs"]) == 2)
    check("moving the pitch under a recorded cell asks first",
          api("POST", "/api/oneoffs/grid/define", {"grid": {**GRID, "pitch_x_um": 600}},
              expect=409).startswith("NEEDS_CONFIRM"))
    d = api("POST", "/api/oneoffs/grid/define", {"grid": {**GRID, "rows": 4}})
    check("growing the grid keeps the cell and the origin",
          len(d["data"]["cells"]["r1c2"]["runs"]) == 2 and d["data"]["grid"]["origin_steps"]["x"] == 1000)

    # ── phase 4: automatic ──────────────────────────────────────
    speed_before = api("GET", "/api/stage")["settings"]["x"]["speed"]
    auto = {"cells": ["r0c0", "r0c1", "r1c0", "r1c1"], "script": "zz_grid_tmpl",
            "vars": {"P": {"base": 100, "d_col": 10, "d_row": 1}, "T": {"base": 30}},
            "y_um": {"base": 0, "d_col": 0, "d_row": 50},
            "waits_ms": {"settle": 10, "cell": 20, "row": 100, "col": 0},
            "stage": {"speed": 4000}}
    p = api("POST", "/api/oneoffs/grid/plan", {**auto, "cell": "r1c1"})
    check("the plan for a cell: its values, its Y, its steps",
          p["vars"] == {"P": 111, "T": 30} and p["y_um"] == 50 and p["target_steps"]["y"] == 150
          and [s["value"] for s in p["steps"]] == [111, 30, 0], p)
    bad = {**auto, "vars": {**auto["vars"], "P": {"base": 5, "d_col": -10}}}
    check("a plan with a cell that cannot run is refused whole",
          "r0c1" in api("POST", "/api/oneoffs/grid/auto/start", bad, expect=400))
    check("a missing variable is refused",
          "variable T" in api("POST", "/api/oneoffs/grid/auto/start",
                              {**auto, "vars": {"P": {"base": 1}}}, expect=400))
    check("Start Scripts starts", api("POST", "/api/oneoffs/grid/auto/start", auto).get("ok") is True)
    check("a second job is refused meanwhile",
          api("POST", "/api/oneoffs/grid/move", {"cell": "r0c0"}, expect=409).startswith("BUSY"))
    wait_idle()
    data = api("GET", "/api/oneoffs/grid/data")["data"]
    entry = data["auto_runs"][-1]
    check("the run and its settings are recorded at the top of the file",
          entry["status"] == "done" and entry["cells"] == ["r0c0", "r0c1", "r1c1", "r1c0"]
          and entry["waits_ms"] == {"settle": 10, "cell": 20, "row": 100, "col": 0}
          and entry["vars"]["P"] == {"base": 100, "d_col": 10, "d_row": 1}, entry)
    got = [data["cells"][k]["runs"][-1] for k in entry["cells"]]
    check("each cell got its own value", [g["vars"]["P"] for g in got] == [100, 110, 111, 101])
    check("each cell went to its own Y", [g["target_steps"]["y"] for g in got] == [50, 50, 150, 150])
    spent = [(g["t_end_ns"] - g["t_start_ns"]) / 1e6 for g in got]
    owed = [10 + 30 + w for w in (20, 120, 20, 20)]
    check("a cell lasts settle + script + its summed wait (never shorter)",
          all(o <= s < o + 150 for o, s in zip(owed, spent)), list(zip(owed, spent)))
    check("stage speed is back to what it was",
          api("GET", "/api/stage")["settings"]["x"]["speed"] == speed_before)

    slow = {**auto, "cells": ["r2c0", "r2c1"], "waits_ms": {"cell": 5000}, "stage": {}}
    api("POST", "/api/oneoffs/grid/auto/start", slow)
    time.sleep(0.4)
    check("mid-run: busy in the first cell", api("GET", "/api/oneoffs/grid/status")["cell"] == "r2c0")
    api("POST", "/api/console/command", {"input": "set_pressure channel=1 pressure=77"})
    t_stop = time.time()
    api("POST", "/api/oneoffs/grid/stop")
    s = wait_idle()
    check("Stop returns at once", time.time() - t_stop < 1.0, time.time() - t_stop)
    check("Stop zeroed every pump channel",
          api("GET", "/api/state")["pump_setpoints"][:2] == [0.0, 0.0], api("GET", "/api/state")["pump_setpoints"])
    check("Stop did not move the stage",
          s["position"] == data["cells"]["r2c0"]["runs"][-1]["target_steps"]
          if "r2c0" in data["cells"] else True)
    data = api("GET", "/api/oneoffs/grid/data")["data"]
    stopped = data["cells"]["r2c0"]["runs"][-1]
    check("the stopped cell is recorded, stays pending, and shows the zero orders",
          stopped["status"] == "stopped" and data["auto_runs"][-1]["status"] == "stopped"
          and "r2c1" not in data["cells"]
          and [x["value"] for x in stopped["steps"] if x.get("source") == "stop"] == [0.0, 0.0], stopped)
    check("the stage is where the stopped cell is", s["position"] == stopped["target_steps"], s["position"])

    # ── phase 5: split recording ────────────────────────────────
    import csv
    clip_src = Path(__file__).resolve().parent.parent / "assets" / "test_clip.avi"
    split = {**auto, "cells": ["r3c0", "r3c1", "r3c2"], "split": True, "record": {"fps": 30},
             "waits_ms": {"settle": 50, "cell": 250}, "stage": {}}
    api("POST", "/api/camera/stop")
    time.sleep(0.5)
    api("POST", "/api/camera/start?filepath=assets/test_clip.avi")
    for _ in range(100):
        if api("GET", "/api/state")["fps_measured"] > 1:
            break
        time.sleep(0.1)
    src_fps = api("GET", "/api/state")["fps_measured"]
    check("the test clip is playing", clip_src.is_file() and src_fps > 1, src_fps)
    run_id = api("POST", "/api/oneoffs/grid/auto/start", split)["run"]
    time.sleep(0.3)
    check("Record is refused while a split run is going",
          "split recording" in str(api("POST", "/api/record/start", {}, expect=409)))
    wait_idle()

    def runs_of(keys):
        cells = api("GET", "/api/oneoffs/grid/data")["data"]["cells"]
        return [cells[k]["runs"][-1] for k in keys]
    got = runs_of(split["cells"])
    ms = lambda a, b: (b - a) / 1e6     # noqa: E731
    check("no dead time: the clip opens on arrival and the cell starts at once",
          all(0 <= ms(g["t_arrived_ns"], g["t_clip_open_ns"]) < 5
              and 0 <= ms(g["t_clip_open_ns"], g["t_start_ns"]) < 2 for g in got),
          [(ms(g["t_arrived_ns"], g["t_clip_open_ns"]), ms(g["t_clip_open_ns"], g["t_start_ns"])) for g in got])
    check("the clip closes the moment the cell ends",
          all(0 <= ms(g["t_end_ns"], g["t_clip_close_ns"]) < 2 for g in got))
    spent = [ms(g["t_start_ns"], g["t_end_ns"]) for g in got]
    # Up to ~20 ms over is seen here, before and after grid_data.json writes
    # moved into travel: GIL contention from clip finalizing and the test
    # video's decoding, all in this one process. perf_counter records it.
    check("cells keep their timing while earlier clips encode (50 + 30 + 250 ms)",
          all(330 <= s < 360 for s in spent), spent)
    for _ in range(300):
        got = runs_of(split["cells"])
        if all(g.get("clip_state") != "encoding" for g in got):
            break
        time.sleep(0.1)
    check("every clip is saved and none is lossy",
          all(g["clip_state"] == "done" and not g["lossy"] for g in got),
          [(g.get("clip_state"), g.get("clip_error"), g.get("lossy")) for g in got])
    for i, (key, g) in enumerate(zip(split["cells"], got), start=1):
        folder = work / g["clip"]
        check(f"{key}: the folder is named for its cell", g["clip"] == f"{run_id}/clip_{i:04d}_{key}"
              and folder.is_dir(), g["clip"])
        names = {p.name for p in folder.iterdir()} if folder.is_dir() else set()
        check(f"{key}: raw video and the data files, no processed.mkv",
              {"raw.mkv", "raw.frames.csv", "data.csv", "data_frames.csv", "data_hardware.csv",
               "data.events.jsonl", "clip.json"} <= names and "processed.mkv" not in names, names)
        if not folder.is_dir():
            continue
        frames = list(csv.DictReader(open(folder / "data_frames.csv", newline="")))
        t = [int(r["perf_counter_ns"]) for r in frames]
        check(f"{key}: every frame's time is inside the clip, in order",
              bool(t) and g["t_clip_open_ns"] <= t[0] and t[-1] <= g["t_clip_close_ns"] and t == sorted(t),
              (len(t), t[:1], g["t_clip_open_ns"], g["t_clip_close_ns"]))
        want = ms(g["t_clip_open_ns"], g["t_clip_close_ns"]) / 1000 * src_fps
        info = json.loads((folder / "clip.json").read_text())
        check(f"{key}: about {want:.0f} frames at {src_fps:.0f} fps, the same count everywhere",
              abs(len(t) - want) <= 3 and info["frames"] == len(t)
              and sum(1 for _ in open(folder / "raw.frames.csv")) - 1 == len(t),
              (len(t), want, info["frames"]))
        hw = list(csv.DictReader(open(folder / "data_hardware.csv", newline="")))
        check(f"{key}: pump and stage read-back at about 100 Hz",
              20 <= len(hw) <= 45 and "pump2_setpoint" in hw[0] and "stage_x" in hw[0], len(hw))
        check(f"{key}: raw.mkv is not empty", (folder / "raw.mkv").stat().st_size > 1000)

    # manual + split: the clip covers the script, start to end
    api("POST", "/api/oneoffs/grid/move", {"cell": "r3c3"})
    wait_idle()
    api("POST", "/api/oneoffs/grid/run", {"cell": "r3c3", "script": "zz_grid_plain", "split": True,
                                          "record": {"fps": 30}})
    wait_idle()
    api("POST", "/api/oneoffs/grid/run", {"cell": "r3c3", "script": "zz_grid_plain", "split": True,
                                          "record": {"fps": 30}, "confirm_rerun": True})
    wait_idle()
    for _ in range(300):
        cell = api("GET", "/api/oneoffs/grid/data")["data"]["cells"]["r3c3"]["runs"]
        if all(r.get("clip_state") == "done" for r in cell):
            break
        time.sleep(0.1)
    check("manual split: two runs, two clips, one run folder",
          len(cell) == 2 and cell[0]["clip"].endswith("clip_0001_r3c3")
          and cell[1]["clip"].endswith("clip_0002_r3c3") and "_manual/" in cell[0]["clip"]
          and all((work / r["clip"] / "raw.mkv").is_file() for r in cell),
          [(r.get("clip"), r.get("clip_state"), r.get("clip_error")) for r in cell])
    check("the second manual clip was already armed: it opened without waiting",
          ms(cell[1]["t_clip_open_ns"], cell[1]["t_start_ns"]) < 2)
    r = api("POST", "/api/record/start", {"output_dir": str(work), "save_location": "normal"})
    check("a normal recording still starts afterwards", isinstance(r, dict) and r.get("ok"), r)
    time.sleep(0.6)
    stopped_rec = api("POST", "/api/record/stop")
    check("and stops cleanly", stopped_rec.get("ok") and stopped_rec.get("frames", 0) > 0, stopped_rec)
    if isinstance(r, dict) and r.get("session"):
        f = list(csv.DictReader(open(Path(r["session"]) / "data_frames.csv", newline="")))
        check("its frame rows carry the grab time, in order",
              len(f) > 2 and [int(x["perf_counter_ns"]) for x in f] == sorted(int(x["perf_counter_ns"]) for x in f))
    api("POST", "/api/camera/stop")

    # ── phase 6: alignment markers ──────────────────────────────
    marks = {"settings": {"offset_um": 100, "length_um": 200, "channel": 2, "pressure": 300, "y_um": 25}}
    check("a zero offset is refused",
          "offset_um" in api("POST", "/api/oneoffs/grid/markers/start",
                             {"settings": {**marks["settings"], "offset_um": 0}}, expect=400))
    api("POST", "/api/oneoffs/grid/markers/start", marks)
    wait_idle()
    corners = api("GET", "/api/oneoffs/grid/data")["data"]["markers"]["corners"]
    check("all four corners are sprayed", all(corners[c]["done"] for c in "abcd"), corners.keys())
    a = [(x["cmd"], x["target"], x["value"]) for x in corners["a"]["steps"]]
    # origin (1000, 50, -200), 0.5 um/step, columns toward -X, rows toward +Z
    check("corner a (the triangle): leg end, pressure on, corner, other leg end, back, pressure back",
          a == [("move_abs", "y", 100.0), ("move_abs", "x", 800.0), ("move_abs", "z", -400.0),
                ("set_pressure", 2, 300.0),
                ("move_abs", "x", 1200.0), ("move_abs", "z", -400.0),
                ("move_abs", "x", 1200.0), ("move_abs", "z", 0.0),
                ("move_abs", "x", 800.0), ("move_abs", "z", -400.0),
                ("set_pressure", 2, 0.0)], a)
    check("the other corners stay open Ls",
          [len(corners[c]["path_steps"]) for c in "abcd"] == [4, 3, 3, 3])
    check("nothing left to spray",
          "already sprayed" in api("POST", "/api/oneoffs/grid/markers/start", marks, expect=400))
    check("a respray asks first",
          api("POST", "/api/oneoffs/grid/markers/start", {**marks, "corners": ["a"]},
              expect=409).startswith("NEEDS_CONFIRM"))

    # ── text ────────────────────────────────────────────────────
    api("POST", "/api/oneoffs/grid/workspace", {"clear": True})
    word = {"text": "Hi", "height_um": 400, "thickness_um": 40, "hatch_um": 20, "settings": {"channel": 2, "pressure": 300}}
    check("text needs a workspace", "workspace" in api("POST", "/api/oneoffs/grid/text/plan", word, expect=400))
    for corner, x, z in (("1", 60000, 60000), ("2", 64000, 62000)):
        for axis, value in (("x", x), ("z", z)):
            api("POST", f"/api/stage/move_abs?axis={axis}&value={value}")
        api("POST", "/api/oneoffs/grid/workspace", {"corner": corner})
    plan = api("POST", "/api/oneoffs/grid/text/plan", word)
    check("the plan is as high as asked", abs(plan["height_um"] - 400) < 2 and not plan["outside"], plan["height_um"])
    api("POST", "/api/oneoffs/grid/text/start", word)
    wait_idle()
    rec = api("GET", "/api/oneoffs/grid/data")["data"]["texts"][-1]
    check("every stroke is sprayed, where the plan said", rec["status"] == "done" and [
        [[q["x"], q["z"]] for q in k["path_steps"]] for k in rec["strokes"]] == plan["paths"], rec["status"])
    check("text again: it asks", api("POST", "/api/oneoffs/grid/text/start", word, expect=409).startswith("NEEDS_CONFIRM"))
finally:
    api("POST", "/api/oneoffs/grid/stop")
    api("POST", "/api/stage/calibration", {"um_per_step": cal_before})
    for name in (*SCRIPTS, "zz_grid_bad"):
        api("DELETE", f"/api/scripts/{name}")

print()
if fails:
    print(f"{len(fails)} FAILED: " + "; ".join(fails))
    sys.exit(1)
print(f"oneoffs_grid_server_check: ok   (files in {work})")
