#!/usr/bin/env python3
"""P3 real-gesture browser checks: ROI rectangle drag, gate drawing, threshold drag.

The MCP browser tool cannot produce a true press/move/release sequence, so these
interaction paths are driven with Playwright against the running server.
Exits non-zero on the first failed assertion.
"""
import json
import sys
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
BASE = "http://127.0.0.1:8765"

_failures = []


def check(name, cond, info=""):
    if cond:
        print(f"ok: {name}")
    else:
        print(f"FAIL: {name} {info}")
        _failures.append(name)


def api(path, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, method=method, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def open_mini_pane(page, pane):
    page.click(f'button.mini-tab[data-pane="{pane}"]')
    page.wait_for_timeout(150)


def canvas_box(page):
    """Fresh canvas rect. Must be re-read after any click: Playwright scrolls
    elements into view, which moves the canvas and invalidates a cached box."""
    return page.eval_on_selector("#draw-canvas", """el => {
        const r = el.getBoundingClientRect();
        return {x: r.x, y: r.y, w: r.width, h: r.height};
    }""")


def stage_canvas(page):
    """Scroll the stream fully into view and return a stable, fresh box."""
    page.eval_on_selector("#stream-container",
                          "el => el.scrollIntoView({block: 'center', inline: 'center'})")
    page.wait_for_timeout(150)
    return canvas_box(page)


def drag(page, fx1, fy1, fx2, fy2, steps=8):
    """Press/move/release a drag across the canvas using fresh coordinates."""
    box = stage_canvas(page)
    assert box["y"] >= 0 and box["y"] + box["h"] <= 1000, f"canvas not fully in view: {box}"
    x1, y1 = box["x"] + box["w"] * fx1, box["y"] + box["h"] * fy1
    x2, y2 = box["x"] + box["w"] * fx2, box["y"] + box["h"] * fy2
    page.mouse.move(x1, y1)
    page.mouse.down()
    page.mouse.move(x2, y2, steps=steps)
    page.mouse.up()
    page.wait_for_timeout(300)
    return box


def click_at(page, fx, fy):
    box = stage_canvas(page)
    page.mouse.click(box["x"] + box["w"] * fx, box["y"] + box["h"] * fy)
    page.wait_for_timeout(150)
    return box


def add_line_gate(page):
    """Open the Add dropdown and pick "Line gate".

    Add is a dropdown, not a direct action: the Gate/Array choice is the whole
    point of the menu, so a test that clicks Add and expects the crosshair is
    driving a UI that no longer exists.
    """
    page.click("#btn-tracker-add")
    page.wait_for_selector('#tracker-add-menu [data-new-tracker="gate"]',
                           state="visible", timeout=5000)
    page.click('#tracker-add-menu [data-new-tracker="gate"]')
    page.wait_for_timeout(150)


def main():
    # Trackers are per server session now (no trackers.json): back up the live set.
    saved = json.dumps(api("/api/trackers")[1]["trackers"])
    api("/api/camera/start?filepath=recordings/test.mkv", "POST")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        # Sections start closed (they are remembered per session); open them as they appear.
        page.add_init_script('new MutationObserver(() => document.querySelectorAll("details.collapsible:not([open])").forEach(d => d.open = true)).observe(document, {childList: true, subtree: true})')
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE + "/", wait_until="domcontentloaded")
        page.wait_for_function(
            "() => { const i = document.getElementById('stream'); return i && i.naturalWidth > 0; }",
            timeout=20000)
        check("stream paints a frame", True)
        box = stage_canvas(page)
        check("canvas has a usable box", box["w"] > 100 and box["h"] > 100, str(box))
        fw, fh = 1936, 1216  # expected full-res frame for recordings/test.mkv

        # 1. Histogram ROI rectangle drag -> backend receives full-res frame bounds.
        open_mini_pane(page, "filters")
        api("/api/histogram/roi", "POST", {"roi": None})
        page.click("#btn-hist-roi")
        check("ROI mode sets crosshair cursor",
              page.eval_on_selector("#draw-canvas", "el => el.style.cursor") == "crosshair")
        drag(page, 0.20, 0.20, 0.60, 0.70)
        status, payload = api("/api/histogram")
        roi = payload.get("roi")
        check("ROI drag sets a rectangle", bool(roi) and len(roi) == 4, str(roi))
        if roi:
            check("ROI is ordered with positive area", roi[0] < roi[2] and roi[1] < roi[3], str(roi))
            # The gesture was 20%..60% across and 20%..70% down the displayed frame.
            check("ROI x matches the dragged fractions",
                  abs(roi[0] - fw * 0.20) < 30 and abs(roi[2] - fw * 0.60) < 30, str(roi))
            check("ROI y matches the dragged fractions",
                  abs(roi[1] - fh * 0.20) < 30 and abs(roi[3] - fh * 0.70) < 30, str(roi))
        check("ROI mode exits after the drag",
              page.eval_on_selector("#draw-canvas", "el => el.style.cursor") == "default")

        # 2. A too-small ROI drag is rejected and must not corrupt the stored ROI.
        page.click("#btn-hist-roi")
        drag(page, 0.30, 0.30, 0.302, 0.302, steps=2)
        status, payload = api("/api/histogram")
        check("degenerate ROI is rejected", payload.get("roi") == roi,
              f"expected {roi}, got {payload.get('roi')}")
        roi = payload.get("roi")

        # 3. Escape cancels an armed draw without touching the backend.
        page.click("#btn-hist-roi")
        page.keyboard.press("Escape")
        drag(page, 0.25, 0.25, 0.55, 0.65)
        status, payload = api("/api/histogram")
        check("Escape cancels the ROI draw", payload.get("roi") == roi,
              f"expected {roi}, got {payload.get('roi')}")
        roi = payload.get("roi")

        # 4. Gate drawing: two clicks create a tracker in full-res frame pixels.
        open_mini_pane(page, "trackers")
        status, before = api("/api/trackers")
        count_before = len(before.get("trackers", []))
        add_line_gate(page)
        check("gate draw arms crosshair",
              page.eval_on_selector("#draw-canvas", "el => el.style.cursor") == "crosshair")
        click_at(page, 0.30, 0.30)
        page.mouse.move(*[stage_canvas(page)["x"] + stage_canvas(page)["w"] * 0.30,
                          stage_canvas(page)["y"] + stage_canvas(page)["h"] * 0.60])
        page.wait_for_timeout(120)
        click_at(page, 0.30, 0.60)
        page.wait_for_timeout(600)
        status, after = api("/api/trackers")
        created = [t for t in after.get("trackers", []) if t["name"] not in
                   {x["name"] for x in before.get("trackers", [])}]
        check("two clicks create exactly one tracker", len(created) == 1,
              f"{count_before} -> {len(after.get('trackers', []))}")
        if created:
            a, b = created[0]["gates"][0]["point_a"], created[0]["gates"][0]["point_b"]
            check("gate x matches the clicked column",
                  abs(a[0] - fw * 0.30) < 30 and abs(b[0] - fw * 0.30) < 30, f"{a} {b}")
            check("gate y spans the clicked rows",
                  abs(a[1] - fh * 0.30) < 30 and abs(b[1] - fh * 0.60) < 30, f"{a} {b}")

        # 4b. A degenerate two-click must not create a tracker.
        status, mid = api("/api/trackers")
        add_line_gate(page)
        click_at(page, 0.45, 0.45)
        click_at(page, 0.451, 0.451)
        page.wait_for_timeout(500)
        status, post = api("/api/trackers")
        check("degenerate gate is rejected", len(post.get("trackers", [])) == len(mid.get("trackers", [])),
              f"{len(mid.get('trackers', []))} -> {len(post.get('trackers', []))}")
        page.keyboard.press("Escape")

        # 5. Threshold drag updates the input and persists to the backend.
        page.click('#trackers-list li.pane-item')
        page.wait_for_timeout(300)
        before_thresh = page.eval_on_selector("#trk-thresh", "el => +el.value")
        plot = page.eval_on_selector("#trk-history", """el => {
            const r = el.getBoundingClientRect();
            return {x: r.x, y: r.y, w: r.width, h: r.height};
        }""")
        page.mouse.move(plot["x"] + plot["w"] * 0.5, plot["y"] + plot["h"] * 0.80)
        page.mouse.down()
        page.mouse.move(plot["x"] + plot["w"] * 0.5, plot["y"] + plot["h"] * 0.20, steps=10)
        page.mouse.up()
        page.wait_for_timeout(600)
        after_thresh = page.eval_on_selector("#trk-thresh", "el => +el.value")
        check("threshold drag raises the value", after_thresh > before_thresh,
              f"{before_thresh} -> {after_thresh}")
        page.wait_for_timeout(400)
        status, final = api("/api/trackers")
        name = page.eval_on_selector("#trk-name", "el => el.value")
        match = next((t for t in final.get("trackers", []) if t["name"] == name), None)
        check("threshold drag persisted to backend",
              match is not None and match["gates"][0]["threshold"] == after_thresh,
              str(match["gates"][0]["threshold"]) if match else "missing")

        check("no uncaught page errors", not errors, str(errors))
        browser.close()

    api("/api/trackers", "PUT", {"trackers": json.loads(saved)})
    print(f"\n{'FAILED: ' + ', '.join(_failures) if _failures else 'all P3 browser checks passed'}")
    sys.exit(1 if _failures else 0)


if __name__ == "__main__":
    main()
