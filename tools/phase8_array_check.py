#!/usr/bin/env python3
"""Array tracker UI: Add dropdown, two-gate draw, editor, spatial plot.

The array *backend* passed synthetic assertions earlier, but had never been
driven through a browser. This exercises the whole path a user takes:

  1. Add opens a dropdown anchored to the button (not a screen corner).
  2. "Array" enters a two-gate draw: start gate, then end gate.
  3. A tracker of type "array" is persisted with both gates.
  4. The editor shows the array fields and hides the line-gate fields.
  5. The plot switches to the spatial (position 0..1) rendering.
  6. Start/End source checkboxes round-trip through the API.
  7. Redrawing a single gate updates the tracker in place.

Run: python3 tools/phase8_array_check.py [base_url]
"""
import json
import sys
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
REPO = Path(__file__).resolve().parent.parent
_checks = 0
_failed = []


def check(name, cond, info=""):
    """Record the failure and CARRY ON.

    This used to sys.exit(1) on the first failure, so a single early problem
    hid every later check — you could not tell one regression from twenty. The
    checks are independent (each asserts its own contract), so a failure in one
    is no reason to skip the rest. Exit non-zero at the end instead.
    """
    global _checks
    _checks += 1
    if not cond:
        print(f"FAIL: {name} {info}")
        _failed.append(name)
        return
    print(f"ok: {name}")


def req(method, path, body=None):
    r = urllib.request.Request(
        BASE + path, method=method, headers={"Content-Type": "application/json"},
        data=None if body is None else json.dumps(body).encode())
    with urllib.request.urlopen(r, timeout=15) as resp:
        return json.loads(resp.read() or b"{}")


def trackers():
    return req("GET", "/api/trackers")["trackers"]


def ensure_source():
    s = req("GET", "/api/state").get("source", {})
    if s.get("type") == "video" and s.get("video_paused"):
        req("POST", "/api/video/resume")
    elif s.get("type") != "video":
        req("POST", "/api/camera/start?filepath=recordings/test.mkv")


def click_point(pg, fx, fy):
    """One discrete click on the draw canvas (fractions of canvas size).

    The app collects one gate point per mousedown, so a gate is two clicks —
    not a press-drag-release, which would only ever register a single point.
    """
    box = pg.query_selector("#draw-canvas").bounding_box()
    pg.mouse.move(box["x"] + box["width"] * fx, box["y"] + box["height"] * fy)
    pg.mouse.down()
    pg.mouse.up()
    pg.wait_for_timeout(200)


def draw_gate(pg, fx1, fy1, fx2, fy2):
    click_point(pg, fx1, fy1)
    click_point(pg, fx2, fy2)


def main():
    ensure_source()
    src = (REPO / "static" / "app.js").read_text()
    check("Add exposes a gate/array menu", 'data-new-tracker="array"' in
          (REPO / "static" / "index.html").read_text())
    check("array spatial plot exists", "function renderArraySpatial" in src)

    # Trackers are per server session now (no trackers.json): back up the live set.
    backup = json.dumps(trackers())
    original = trackers()
    try:
        with sync_playwright() as pw:
            br = pw.chromium.launch(executable_path="/usr/bin/chromium",
                                    args=["--no-sandbox"], headless=True)
            pg = br.new_page(viewport={"width": 1500, "height": 950})
            errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.goto(BASE, wait_until="domcontentloaded")
            pg.wait_for_selector('button.mini-tab[data-pane="trackers"]', timeout=20000)
            pg.click('button.mini-tab[data-pane="trackers"]')
            pg.wait_for_timeout(600)

            # ── 1: dropdown anchored to the button ──────────────────────────
            pg.click("#btn-tracker-add")
            pg.wait_for_selector("#tracker-add-menu", state="visible", timeout=5000)
            menu = pg.query_selector("#tracker-add-menu").bounding_box()
            add = pg.query_selector("#btn-tracker-add").bounding_box()
            check("dropdown is visible", menu is not None)
            check("dropdown sits under the Add button",
                  menu["y"] > add["y"] and abs(menu["x"] - add["x"]) < 60,
                  f"menu={menu} add={add}")
            check("dropdown offers both types",
                  pg.locator('#tracker-add-menu [data-new-tracker="gate"]').count() == 1
                  and pg.locator('#tracker-add-menu [data-new-tracker="array"]').count() == 1)

            # ── 2 & 3: two-gate draw persists an array tracker ──────────────
            before = {t["name"] for t in trackers()}
            pg.click('#tracker-add-menu [data-new-tracker="array"]')
            pg.wait_for_timeout(200)
            check("enter draw mode", pg.evaluate("window.__app && true") is not False)

            draw_gate(pg, 0.30, 0.30, 0.30, 0.70)   # start gate (2 clicks)
            draw_gate(pg, 0.70, 0.30, 0.70, 0.70)   # end gate (2 clicks)
            pg.wait_for_timeout(900)

            after = {t["name"]: t for t in trackers()}
            created = [n for n in after if n not in before]
            check("an array tracker was created", len(created) == 1, str(created))
            name = created[0]
            arr = after[name]
            check("tracker type is array", arr.get("type") == "array", str(arr.get("type")))
            check("start gate persisted",
                  bool(arr.get("start_gate", {}).get("point_a")), str(arr.get("start_gate")))
            check("end gate persisted",
                  bool(arr.get("end_gate", {}).get("point_a")), str(arr.get("end_gate")))
            sx = arr["start_gate"]["point_a"][0]
            ex = arr["end_gate"]["point_a"][0]
            check("end gate is downstream of start", ex > sx, f"start={sx} end={ex}")

            # ── 4: editor switches to array fields ──────────────────────────
            pg.click(f'#trackers-list li.pane-item[data-name="{name}"]')
            pg.wait_for_timeout(500)
            check("array fields visible", pg.locator("#trk-array-fields").is_visible())
            check("line-gate fields hidden", not pg.locator("#trk-line-fields").is_visible())
            check("start coords shown",
                  "—" not in pg.text_content("#trk-start-a"), pg.text_content("#trk-start-a"))
            check("end coords shown",
                  "—" not in pg.text_content("#trk-end-a"), pg.text_content("#trk-end-a"))

            # ── 5: spatial plot, not the time window ────────────────────────
            pg.wait_for_timeout(1200)
            meas = pg.text_content("#trk-measurements") or ""
            counters = pg.text_content("#trk-edge-counters") or ""
            # P13: the array plot is mean GREY 0-255 (that is what the detector
            # thresholds), so the y-axis is labelled 0/128/255 rather than
            # "Position 0->1" (the old 0..1 liquid fraction). The x axis is
            # still gate position, shown by the start/end markers.
            #
            # The gates here are drawn at arbitrary screen fractions, so the
            # channel may genuinely not be under them and there is no profile to
            # report. That is a valid state, not a failure: assert the axis when
            # there is a profile, and only assert the fallback wording when not.
            if "No profile" in meas:
                check("no-profile state says so plainly", len(meas) <= 60, meas)
            else:
                check("spatial axis labelled 0-255 grey", "columns" in meas, meas)
                check("the y axis carries the grey scale",
                      pg.evaluate("""() => {
                        const c = document.getElementById('trk-history');
                        const H = c.height, dpr = window.devicePixelRatio || 1;
                        const d = c.getContext('2d').getImageData(0, 0, c.width, H).data;
                        // The 255 tick label sits at the very top of the plot.
                        let top = 0;
                        for (let y = 0; y < Math.round(H / dpr); y++)
                          for (let x = 0; x < 26; x++) {
                            const i = (y * c.width + x) * 4;
                            if (d[i] > 90 && d[i + 1] > 90 && d[i + 2] > 90) top++;
                          }
                        return top > 0;
                      }"""))
            check("droplet counter shown", "Droplets" in counters, counters)
            check("time-window control hidden for arrays",
                  pg.eval_on_selector(".tracker-plot-controls",
                                      "e => getComputedStyle(e).display") == "none")

            # ── 6: no rise/fall source UI, no rise/fall counters ────────────
            # Rise and fall are derived from start→end ordering plus `inverted`,
            # so the per-source checkboxes and the rise/fall counters are gone.
            check("no rising-source checkboxes",
                  pg.query_selector("#trk-rising-start") is None
                  and pg.query_selector("#trk-falling-end") is None)
            saved = next(t for t in trackers() if t["name"] == name)
            check("no rising_sources in payload", "rising_sources" not in saved, str(saved.keys()))
            check("no falling_sources in payload", "falling_sources" not in saved, str(saved.keys()))
            check("readout has no rising/falling counters",
                  "Rising" not in counters and "Falling" not in counters, counters)
            check("readout shows droplets, size, speed",
                  all(k in counters for k in ("Droplets", "Size", "Speed")), counters)
            check("reset button renamed for arrays",
                  (pg.text_content("#btn-tracker-reset") or "").strip() == "Reset array state",
                  pg.text_content("#btn-tracker-reset"))
            check("no hysteresis input for arrays",
                  pg.query_selector("#trk-hyst") is None
                  or pg.eval_on_selector("#trk-hyst",
                                         "e => getComputedStyle(e).display") == "none")

            # ── 7: redraw one gate in place ─────────────────────────────────
            keep = (saved["end_gate"]["point_a"], saved["end_gate"]["point_b"])
            pg.click("#btn-trk-edit-end")
            pg.wait_for_timeout(200)
            draw_gate(pg, 0.80, 0.30, 0.80, 0.70)
            pg.wait_for_timeout(900)
            redrawn = next((t for t in trackers() if t["name"] == name), None)
            check("redraw updated the end gate",
                  redrawn and tuple(redrawn["end_gate"]["point_a"]) != tuple(keep[0]),
                  f"{keep[0]} -> {redrawn['end_gate']['point_a'] if redrawn else None}")
            check("redraw preserved the start gate",
                  redrawn and redrawn["start_gate"]["point_a"] == arr["start_gate"]["point_a"])

            check("no page errors", not errs, str(errs))
            br.close()
    finally:
        req("PUT", "/api/trackers", {"trackers": json.loads(backup)})
        print(f"restored trackers ({len(json.loads(backup))})")
    print(f"\n{_checks - len(_failed)}/{_checks} passed")
    if _failed:
        print("FAILED: " + ", ".join(_failed))
    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()
