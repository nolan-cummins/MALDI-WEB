#!/usr/bin/env python3
"""On-Demand Deposition: results written beside the recording, end to end.

Against a running server playing drops.avi (a gate on it flips light/dark about
every 0.7 s, standing in for the emitter tip). Runs the loop while recording and
checks the recording's folder gets deposition_results.json / .csv with each
cycle's table row, the stage x-y-z it was deposited at, and the pressures
applied; and that nothing is written when no recording is running.

Run: python tools/deposition_results_check.py [base_url]
"""
import csv
import json
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        fails.append(name)


def api(method, path, body=None, ok_codes=(200,)):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, method=method, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raise SystemExit(f"{method} {path} -> {e.code} {e.read().decode()[:200]}")


SCRIPTS = {
    "zz_gen": [{"set_pressure": {"channel": 2, "pressure": 800}}, {"wait": 20},
               {"set_pressure": {"channel": 2, "pressure": 320}}],
    "zz_push": [{"set_pressure": {"channel": 1, "pressure": 150}}],
    "zz_mw": [{"move_abs": {"axis": "x", "distance": 111}}],
    "zz_mo": [{"move_abs": {"axis": "x", "distance": 222}}],
}
TIP = {"name": "zz_tip", "type": "gate", "enabled": True, "actions": [],
       "gates": [{"point_a": [10, 200], "point_b": [60, 200], "name": "g", "threshold": 128}]}
SETTINGS = {"scripts": {"generate": "zz_gen", "push_water": "zz_push", "push_oil": "zz_push",
                        "move_water": "zz_mw", "move_oil": "zz_mo"},
            "trackers": {"droplet": "", "tip": "zz_tip"}, "invert": False,
            "debounce_ms": 60, "settle_generate_ms": 50, "settle_push_ms": 50,
            "max_pushes": 50, "timeout_s": 60}


def run_loop(cycles):
    api("POST", "/api/oneoffs/deposition/start", SETTINGS)
    deadline = time.time() + 40
    while time.time() < deadline:
        st = api("GET", "/api/oneoffs/deposition/status")
        if st["cycle"] >= cycles or not st["running"]:
            break
        time.sleep(0.2)
    api("POST", "/api/oneoffs/deposition/stop")
    return api("GET", "/api/oneoffs/deposition/status")


original = api("GET", "/api/trackers")["trackers"]
try:
    api("POST", "/api/camera/start?filepath=recordings/drops.avi")
    for name, cmds in SCRIPTS.items():
        api("PUT", f"/api/scripts/{name}", {"commands": cmds})
    api("PUT", "/api/trackers", {"trackers": original + [TIP]})
    time.sleep(1.5)

    # not recording: the table fills, nothing is written
    st = run_loop(2)
    check("loop completes cycles without a recording", st["cycle"] >= 2 and not st["error"], st)
    existing = {p.name for p in Path("recordings").iterdir()}

    # recording: results land in the session folder
    started = api("POST", "/api/record/start", {})
    folder = Path(started.get("folder") or started.get("session") or started.get("path") or "")
    check("recording started in a folder", folder.is_dir(), started)
    st = run_loop(3)
    api("POST", "/api/record/stop")
    for _ in range(100):
        if not api("GET", "/api/state").get("record_draining"):
            break
        time.sleep(0.3)
    check("loop completed 3 cycles while recording", st["cycle"] >= 3 and not st["error"], st)
    jpath, cpath = folder / "deposition_results.json", folder / "deposition_results.csv"
    check("results.json and results.csv are beside the recording", jpath.is_file() and cpath.is_file(),
          sorted(p.name for p in folder.iterdir()))
    doc = json.loads(jpath.read_text()) if jpath.is_file() else {"rows": []}
    rows = doc["rows"]
    check("one row per cycle", len(rows) >= 3 and [r["cycle"] for r in rows][:3] == [1, 2, 3], [r["cycle"] for r in rows])
    check("rows are phase-tagged", all(r["phase"] in ("water", "oil") for r in rows))
    check("each row has an x-y-z position", all(set(r["position"]) == {"x", "y", "z"} for r in rows), rows[0]["position"])
    water = next((r for r in rows if r["phase"] == "water"), None)
    oil = next((r for r in rows if r["phase"] == "oil"), None)
    # Each droplet lands where the PREVIOUS cycle's move left the stage: water
    # is followed by the oil spot (x=222), oil by the water spot (x=111).
    expect = [rows[0]["position"]["x"]] + [222.0 if r["phase"] == "water" else 111.0 for r in rows[:-1]]
    check("x is where the stage was when the droplet landed (before its move)",
          [r["position"]["x"] for r in rows] == expect, ([r["position"]["x"] for r in rows], expect))
    gen = [c for c in rows[0]["pressure_commands"] if c["stage"] == "generate"]
    check("generate's pressure orders are logged in order",
          [(c["channel"], c["mbar"]) for c in gen] == [(2, 800.0), (2, 320.0)], rows[0]["pressure_commands"])
    check("push's pressure orders are logged",
          rows[0]["pushes"] == 0 or any(c["stage"] == "push" and c["channel"] == 1 and c["mbar"] == 150.0
                                        for c in rows[0]["pressure_commands"]), rows[0]["pressure_commands"])
    check("pressures at deposit are the pump setpoints", rows[0]["pressures_at_deposit_mbar"][1] == 320.0
          and rows[-1]["pressures_at_deposit_mbar"][0] in (0.0, 150.0), rows[0]["pressures_at_deposit_mbar"])
    with open(cpath) as fh:
        table = list(csv.reader(fh))
    check("csv has the same rows", len(table) - 1 == len(rows) and table[0][:3] == ["cycle", "phase", "pushes"], table[:2])
    check("csv carries x/y/z and per-channel pressures",
          {"x", "y", "z", "P2_generate_peak_mbar", "P2_at_deposit_mbar"} <= set(table[0]), table[0])
    peak = table[1][table[0].index("P2_generate_peak_mbar")]
    check("csv generate peak is the 800 mBar pulse", peak == "800.0", peak)
    check("no folder was created for the unrecorded loop",
          {p.name for p in Path("recordings").iterdir()} - existing <= {folder.name}, "")
finally:
    try:
        shutil.rmtree(folder)       # the recording this check made
    except (NameError, OSError):
        pass
    try:
        api("POST", "/api/oneoffs/deposition/stop")
    except SystemExit:
        pass
    for name in SCRIPTS:
        try:
            req = urllib.request.Request(BASE + f"/api/scripts/{name}", method="DELETE")
            urllib.request.urlopen(req, timeout=10)
        except Exception:
            pass
    api("PUT", "/api/trackers", {"trackers": original})

print("\nFAILED: " + ", ".join(fails) if fails else "\nall ok")
sys.exit(1 if fails else 0)
