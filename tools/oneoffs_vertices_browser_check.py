#!/usr/bin/env python3
"""Spontaneous Characterization: the 8 vertices are recorded first.

The operator only judges each vertex yes/no by hand; the run then characterizes
them like any other point, before the sample. Drives the real One-Offs pane
against a running server (drops.avi as the source, no tracker, no pumps):
Generate shows the vertices, Save writes them as the first 8 points, Record
visits them first, and each vertex folder carries a results.json marked
"vertex".

Run: python tools/oneoffs_vertices_browser_check.py [base_url]
"""
import json
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
ROWS = [(200, 150, 250), (265, 215, 315), (332, 283, 382), (400, 350, 450)]
fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        fails.append(name)


def api(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, method=method, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode() or "{}")


with tempfile.TemporaryDirectory() as tmp, sync_playwright() as p:
    out = Path(tmp) / "run"
    api("POST", "/api/camera/start?filepath=recordings/drops.avi")
    browser = p.chromium.launch(executable_path="/opt/pw-browsers/chromium")
    pg = browser.new_page(viewport={"width": 1700, "height": 1100})
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(BASE)
    time.sleep(2)
    pg.click('button.mini-tab[data-pane="oneoffs"]')
    pg.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
    for i, row in enumerate(ROWS):
        for key, v in zip(("P_w", "P_o_low", "P_o_high"), row):
            pg.fill(f'.lhs-v[data-row="{i}"][data-key="{key}"]', str(v))
    pg.fill("#lhs-n", "6")
    pg.fill("#lhs-seed", "3")
    pg.select_option("#lhs-design", "lhs")
    pg.click("#btn-lhs-generate")
    pg.wait_for_function("document.getElementById('btn-lhs-generate').textContent === 'Generate'", timeout=30000)
    info = pg.text_content("#lhs-gen-info")
    check("readout says the vertices come first", "8 vertices first, then 6" in info, info)
    check("14 points: 8 vertices + 6", info.startswith("14 points"), info)

    pg.fill("#lhs-dir", str(out))
    pg.select_option("#lhs-tracker", "")
    pg.fill("#lhs-duration", "0.5")
    pg.fill("#lhs-settle", "0.2")
    pg.click("#btn-lhs-save")
    time.sleep(1.5)
    cfg = json.loads((out / "config.json").read_text())
    kinds = [pt["kind"] for pt in cfg["points"]]
    check("saved: first 8 are vertices", kinds == ["vertex"] * 8 + ["sample"] * 6, kinds)
    want = [[r[0], r[1]] if k == 0 else [r[0], r[2]] for r in ROWS for k in (0, 1)]
    check("saved: vertices are the entered corners, row by row",
          [[pt["P_w"], pt["P_o"]] for pt in cfg["points"][:8]] == want)
    check("saved: N is the sample size", cfg["lhs"]["n"] == 6 and cfg["lhs"]["n_vertices"] == 8, cfg["lhs"])

    # Load it back: the pane must restore N=6 (not 14) and the vertex split.
    pg.reload()
    time.sleep(2)
    pg.click('button.mini-tab[data-pane="oneoffs"]')
    pg.fill("#lhs-dir", str(out))
    pg.click("#btn-lhs-load")
    time.sleep(1.5)
    check("load restores N and the split", pg.input_value("#lhs-n") == "6"
          and "8 vertices first, then 6" in pg.text_content("#lhs-gen-info"), pg.text_content("#lhs-gen-info"))

    pg.click("#btn-lhs-record")
    deadline = time.time() + 120
    seen = []
    while time.time() < deadline:
        s = api("GET", "/api/oneoffs/lhs/status")
        if s.get("current") and (not seen or seen[-1] != s["current"]["i"]):
            seen.append(s["current"]["i"])
        if not s["running"]:
            break
        time.sleep(0.1)
    st = api("GET", "/api/oneoffs/lhs/status")
    check("run finished", st["phase"] == "done" and st["done_count"] == 14, st)
    check("points were visited in order, vertices first", seen == sorted(seen) and seen[:8] == list(range(8)), seen)
    check("status counts the vertices", st["vertices_done"] == 8 and st["vertices_total"] == 8, st)
    cfg = json.loads((out / "config.json").read_text())
    stamps = [pt["completed_at"] for pt in cfg["points"]]
    check("vertices completed before the sample", max(stamps[:8]) <= min(stamps[8:]), stamps)
    res = [json.loads((out / pt["folder"] / "results.json").read_text()) for pt in cfg["points"]]
    check("every vertex has results marked vertex",
          all(r["kind"] == "vertex" for r in res[:8]) and all(r["kind"] == "sample" for r in res[8:]))
    check("a vertex was recorded like any point",
          all((out / cfg["points"][0]["folder"] / f).exists() for f in ("processed.mkv", "data.csv", "manifest.json")))
    rows = (out / "lhs_points.csv").read_text().strip().splitlines()
    check("csv: kind column, 14 rows", rows[0].split(",")[1] == "kind" and len(rows) == 15, rows[:2])
    pg.screenshot(path=str(Path(tmp) / "pane.png"))
    check("no page errors", not errs, errs)
    browser.close()

print("\nall checks passed" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
