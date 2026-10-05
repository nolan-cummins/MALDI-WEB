#!/usr/bin/env python3
"""Array trackers in the browser: draw, redraw, and nothing auto-fitted.

Real mouse gestures against a running server (the check loads drops.avi: a
horizontal channel, so a wall detector WOULD find walls and snap the lines to
them if anything still ran one; the lines here deliberately overshoot them).
Covers the three things that were wrong:

  * creating an array started wall detection on the first frame and rewrote the
    operator's lines to whatever it found;
  * the Redraw buttons did nothing: the server kept the old geometry;
  * the channel outline must be the four-sided shape the two lines make.

Run: python tools/array_redraw_browser_check.py [base_url]
"""
import json
import sys
import time
import urllib.error
import urllib.request

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        fails.append(name)


def api(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, method=method, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def tracker(name):
    return next((t for t in api("GET", "/api/trackers")[1]["trackers"] if t["name"] == name), None)


def box(pg):
    pg.eval_on_selector("#stream-container", "el => el.scrollIntoView({block: 'center', inline: 'center'})")
    pg.wait_for_timeout(120)
    return pg.eval_on_selector("#draw-canvas", """el => {
        const r = el.getBoundingClientRect(); return {x: r.x, y: r.y, w: r.width, h: r.height}; }""")


def click(pg, fx, fy):
    b = box(pg)
    pg.mouse.click(b["x"] + b["w"] * fx, b["y"] + b["h"] * fy)
    pg.wait_for_timeout(180)


def draw_line(pg, a, b):
    click(pg, *a)
    click(pg, *b)


def live(pg, name):
    """The tracker's live telemetry entry (quad, wall_detections), over the real socket."""
    return pg.evaluate("""(name) => new Promise(resolve => {
        const ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws/trackers');
        const done = v => { try { ws.close(); } catch (e) {} resolve(v); };
        setTimeout(() => done(null), 6000);
        ws.onmessage = ev => {
          const m = JSON.parse(ev.data);
          const t = (m.trackers || []).find(x => x.name === name && x.quad && x.quad.length === 4);
          if (t) done({quad: t.quad, wall_detections: t.wall_detections});
        };
    })""", name)


def same_points(quad, pts, tol=1.0):
    return all(any(abs(q[0] - p[0]) <= tol and abs(q[1] - p[1]) <= tol for q in quad) for p in pts)


CLIP = "recordings/drops.avi"
s, _ = api("POST", f"/api/camera/start?filepath={CLIP}")
for _ in range(40):
    if api("GET", "/api/state")[1].get("frame_w"):
        break
    time.sleep(0.25)

errors = []
with sync_playwright() as pw:
    br = pw.chromium.launch()
    pg = br.new_page(viewport={"width": 1700, "height": 1100})
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(BASE, wait_until="load", timeout=20000)
    pg.wait_for_timeout(1500)
    pg.click('button.mini-tab[data-pane="trackers"]')
    pg.wait_for_timeout(300)

    # ── create: start gate, then end gate ──
    pg.click("#btn-tracker-add")
    pg.click('[data-new-tracker="array"]')
    draw_line(pg, (0.25, 0.33), (0.27, 0.60))            # a slightly slanted start gate, overshooting the walls
    draw_line(pg, (0.75, 0.28), (0.75, 0.65))            # a longer end gate: a trapezoid
    pg.wait_for_timeout(1500)
    names = [t["name"] for t in api("GET", "/api/trackers")[1]["trackers"]]
    name = next((n for n in names if n.startswith("Array")), None)
    check("an array tracker was created", name is not None, names)
    t0 = tracker(name)
    sg, eg = t0["start_gate"], t0["end_gate"]
    check("the gates are exactly the two lines drawn (not re-fitted to anything)",
          abs(sg["point_a"][0] - sg["point_b"][0]) > 5 and abs(eg["point_a"][0] - eg["point_b"][0]) < 1.0
          and abs(eg["point_b"][1] - eg["point_a"][1]) > abs(sg["point_b"][1] - sg["point_a"][1]),
          (sg["point_a"], sg["point_b"], eg["point_a"], eg["point_b"]))
    check("no 'roi' is saved with the tracker", "roi" not in t0, list(t0))

    pg.wait_for_timeout(1500)
    again = tracker(name)
    check("the gates have not moved a second later (nothing fits them on the first frame)",
          again["start_gate"]["point_a"] == sg["point_a"] and again["end_gate"]["point_b"] == eg["point_b"],
          (again["start_gate"]["point_a"], sg["point_a"]))
    lv = live(pg, name)
    check("the outline reaches the browser", lv is not None)
    if lv:
        corners = [sg["point_a"], sg["point_b"], eg["point_a"], eg["point_b"]]
        check("the outline is the four-sided polygon of the two lines", same_points(lv["quad"], corners), (lv["quad"], corners))
        check("no wall detection has run", lv["wall_detections"] == 0, lv["wall_detections"])

    # ── redraw the start gate ──
    check("the Start Redraw button is visible", pg.is_visible("#btn-trk-edit-start"))
    pg.click("#btn-trk-edit-start")
    draw_line(pg, (0.40, 0.30), (0.40, 0.62))
    pg.wait_for_timeout(1500)
    t1 = tracker(name)
    check("Redraw start replaced the start gate",
          t1["start_gate"]["point_a"] != sg["point_a"] and abs(t1["start_gate"]["point_a"][0] - t1["start_gate"]["point_b"][0]) < 1.0,
          t1["start_gate"])
    check("...and left the end gate alone", t1["end_gate"]["point_a"] == eg["point_a"] and t1["end_gate"]["point_b"] == eg["point_b"])
    pg.wait_for_timeout(1500)
    t1b = tracker(name)
    check("the redrawn gate stays where it was drawn (the server no longer reverts it)",
          t1b["start_gate"]["point_a"] == t1["start_gate"]["point_a"], (t1b["start_gate"], t1["start_gate"]))
    lv = live(pg, name)
    if lv:
        corners = [t1b["start_gate"]["point_a"], t1b["start_gate"]["point_b"], t1b["end_gate"]["point_a"], t1b["end_gate"]["point_b"]]
        check("the outline follows the redrawn gate", same_points(lv["quad"], corners), (lv["quad"], corners))

    # ── redraw the end gate ──
    pg.click("#btn-trk-edit-end")
    draw_line(pg, (0.85, 0.34), (0.88, 0.58))
    pg.wait_for_timeout(1500)
    t2 = tracker(name)
    check("Redraw end replaced the end gate", t2["end_gate"]["point_a"] != eg["point_a"], t2["end_gate"])
    check("...and left the start gate alone", t2["start_gate"]["point_a"] == t1b["start_gate"]["point_a"])
    pg.wait_for_timeout(1200)
    lv = live(pg, name)
    if lv:
        t2b = tracker(name)
        corners = [t2b["start_gate"]["point_a"], t2b["start_gate"]["point_b"], t2b["end_gate"]["point_a"], t2b["end_gate"]["point_b"]]
        check("the outline follows both redrawn gates", same_points(lv["quad"], corners), (lv["quad"], corners))
        check("still no wall detection", lv["wall_detections"] == 0, lv["wall_detections"])

    # ── drawn in the opposite direction: the quad must not twist ──
    pg.click("#btn-trk-edit-end")
    draw_line(pg, (0.85, 0.58), (0.85, 0.34))            # dragged bottom to top this time
    pg.wait_for_timeout(1500)
    lv = live(pg, name)
    t3 = tracker(name)
    if lv:
        q = lv["quad"]
        # a convex quad: consecutive cross products all share a sign
        cr = []
        for i in range(4):
            p0, p1, p2 = q[i], q[(i + 1) % 4], q[(i + 2) % 4]
            cr.append((p1[0] - p0[0]) * (p2[1] - p1[1]) - (p1[1] - p0[1]) * (p2[0] - p1[0]))
        check("a line dragged the other way still gives an untwisted outline",
              all(c > 0 for c in cr) or all(c < 0 for c in cr), (q, cr))

    # ── Fit is optional and explicit ──
    before = tracker(name)
    with pg.expect_response(lambda r: "recalibrate" in r.url, timeout=20000) as ri:
        pg.click("#btn-trk-recalibrate")
    body = json.loads(ri.value.text())
    check("Fit to walls answers", ri.value.status == 200 and isinstance(body.get("snapped"), bool), body)
    pg.wait_for_timeout(1200)
    after = tracker(name)
    # Whether the walls are found depends on the frame the clip is on (a droplet
    # sitting on the corridor defeats it), so both outcomes are checked: a hit
    # moves the gates and the outline follows, a miss changes nothing.
    if body.get("snapped"):
        check("Fit moved the gates (and only Fit does)",
              after["start_gate"] != before["start_gate"] or after["end_gate"] != before["end_gate"], after["start_gate"])
        lv = live(pg, name)
        if lv:
            corners = [after["start_gate"]["point_a"], after["start_gate"]["point_b"],
                       after["end_gate"]["point_a"], after["end_gate"]["point_b"]]
            check("after Fit the outline is the fitted gates", same_points(lv["quad"], corners), (lv["quad"], corners))
            check("Fit is the only detection that ran", lv["wall_detections"] >= 1, lv["wall_detections"])
    else:
        check("a miss leaves the gates as drawn",
              after["start_gate"] == before["start_gate"] and after["end_gate"] == before["end_gate"])
    label = pg.inner_text("#btn-trk-recalibrate").strip()
    check("the button is labelled as the optional fit", "Fit" in label, label)
    check("no page errors", not errors, errors[:3])
    br.close()

api("PUT", "/api/trackers", {"trackers": []})
print()
print("FAILED: " + ", ".join(fails) if fails else "all array redraw checks passed")
sys.exit(1 if fails else 0)
