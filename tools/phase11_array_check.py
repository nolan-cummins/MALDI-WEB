#!/usr/bin/env python3
"""P11 validation: array channel geometry, driven through a real browser.

The array had never been exercised end to end in a browser — only through the
synthetic checks and the API. These are the regressions that actually bit:

  1. The channel quad must be a RECTANGLE. The old wall picker produced a
     66px-wide start gate and a 42px-wide end gate for one 33px channel, which
     is the deformed yellow trapezoid. Assert the two gate widths agree.
  2. Threshold, edge and save changes must NOT move the geometry. Wall
     detection used to re-run on every PUT /api/trackers, so the overlay
     jumped each time. Assert the quad is bit-identical across saves.
  3. Recalibrate re-crops the gates to be perpendicular to the flow and equal
     at both ends.
  4. The overlay stays painted while a gate draw is armed.
  5. Ctrl pans instead of placing.
  6. Escape cancels an armed draw.
  7. No page errors for the whole run.

Run: python3 tools/phase11_array_check.py [base_url]
"""
import json
import math
import sys
import urllib.error
import urllib.request

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
NAME = "test"
_checks = 0
_failed = []


def check(name, cond, info=""):
    global _checks
    _checks += 1
    if not cond:
        print(f"FAIL: {name} {info}")
        _failed.append(name)
    else:
        print(f"ok: {name}")


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, method=method,
                                 headers={"Content-Type": "application/json"}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return {"error": exc.read().decode()}


def get_tracker(name=NAME):
    for t in api("GET", "/api/trackers").get("trackers", []):
        if t["name"] == name:
            return t
    return None


def quads_from_ws(ws_url, name, want=8):
    """Pull telemetry frames carrying a quad for `name` off the socket."""
    import asyncio

    import websockets

    async def run():
        out, counts = [], []
        async with websockets.connect(ws_url, max_size=8 * 1024 * 1024) as ws:
            for _ in range(want * 20):
                msg = json.loads(await ws.recv())
                for t in msg["trackers"]:
                    if t["name"] == name and t.get("quad"):
                        out.append(t["quad"])
                        counts.append(t.get("wall_detections"))
                if len(out) >= want:
                    break
        return out, counts

    return asyncio.run(asyncio.wait_for(run(), 10))


def edge(quad, i, j):
    (ax, ay), (bx, by) = quad[i], quad[j]
    return math.hypot(ax - bx, ay - by)


def flat(quad):
    """[x, y] pairs -> a flat list of scalars, so two quads can be compared."""
    return [v for point in quad for v in point]


def check_backend(ws_url, before):
    # ── 1. the quad is a rectangle ──
    quads, _ = quads_from_ws(ws_url, NAME, 12)
    check("telemetry carries a channel quad", len(quads) >= 4, f"got {len(quads)}")
    if quads:
        ws = [edge(q, 0, 1) for q in quads]        # start-gate edge
        we = [edge(q, 3, 2) for q in quads]        # end-gate edge
        delta = max(abs(a - b) for a, b in zip(ws, we))
        check("start and end of the quad are the same width", delta <= 2.0,
              f"max delta {delta:.1f}px (start {min(ws):.0f}-{max(ws):.0f}, "
              f"end {min(we):.0f}-{max(we):.0f})")
        drift = max(max(abs(a - b) for a, b in zip(flat(q), flat(quads[0]))) for q in quads)
        check("quad does not drift frame to frame", drift <= 1.0, f"{drift:.2f}px")
        check("quad is the size of the channel, not the drawn gates", 4 < min(ws) < 120,
              f"width {min(ws):.0f}px")

    # ── 2. saves must not move the geometry ──
    # Comparing the quad before/after is NOT enough on its own: if the channel
    # is stable, a redundant re-detection can land on the same answer and the
    # comparison passes. So assert the thing that actually matters directly —
    # the detection counter must not move.
    ref = quads[0] if quads else None
    tr = api("GET", "/api/trackers")["trackers"]
    mine = [t for t in tr if t["name"] == NAME][0]
    original = mine["threshold"]
    _, before_counts = quads_from_ws(ws_url, NAME, 4)
    try:
        for value in (60, 90, 160, 200, original):
            mine["threshold"] = value
            api("PUT", "/api/trackers", {"trackers": tr})
        mine["actions"] = [dict(mine["actions"][0], edge="falling")]
        api("PUT", "/api/trackers", {"trackers": tr})
        after, after_counts = quads_from_ws(ws_url, NAME, 6)
        base = before_counts[-1] if before_counts else 0
        latest = after_counts[-1] if after_counts else 0
        check("5 threshold saves + an edge change trigger NO re-detection",
              latest == base, f"detections {base} -> {latest}")
        if ref and after:
            moved = max(max(abs(a - b) for a, b in zip(flat(q), flat(ref))) for q in after)
            check("...and the quad is bit-identical", moved == 0.0, f"moved {moved:.3f}px")
    finally:
        mine["threshold"] = original
        mine["actions"] = [dict(mine["actions"][0], edge="rising")]
        api("PUT", "/api/trackers", {"trackers": tr})

    # steady frames must not re-detect either
    _, idle_counts = quads_from_ws(ws_url, NAME, 20)
    if len(idle_counts) >= 2:
        check("steady frames do not re-detect the channel",
              idle_counts[-1] == idle_counts[0],
              f"{idle_counts[0]} -> {idle_counts[-1]} over {len(idle_counts)} frames")

    # ── 3. recalibrate re-crops the gates to the channel ──
    result = api("POST", f"/api/trackers/{NAME}/recalibrate?snap=true")
    check("recalibrate reports it snapped the gates", result.get("snapped") is True,
          str(result)[:160])
    if result.get("snapped"):
        t = get_tracker()
        check("snapped gates are the same length at both ends",
              abs(gate_len(t["start_gate"]) - gate_len(t["end_gate"])) <= 2.0,
              f"start {gate_len(t['start_gate']):.1f}px end {gate_len(t['end_gate']):.1f}px")
        check("snapped gates are parallel to each other",
              abs(gate_tilt(t["start_gate"]) - gate_tilt(t["end_gate"])) <= 1.0,
              f"start {gate_tilt(t['start_gate']):.2f} deg, end {gate_tilt(t['end_gate']):.2f} deg")
        check("snapped gates span a plausible channel width",
              4 < gate_len(t["start_gate"]) < 120, f"{gate_len(t['start_gate']):.1f}px")
        # (An earlier version asserted "narrower than the hand-drawn gates", but
        # that is only true on the FIRST snap — the check has to be re-runnable,
        # and by the second run the gates are already snapped.)
        # persist exactly the way the client does
        api("PUT", "/api/trackers", {"trackers": api("GET", "/api/trackers")["trackers"]})

    # ── 3b. the regression itself: HAND-DRAWN gates must still yield a
    #    rectangle. This is the state the bug was reported in — two gates drawn
    #    by hand, 57px and 54px long, one of them 2 degrees off vertical. The old
    #    wall picker turned that into a 66px/42px trapezoid. Without this case
    #    the check is weak: once the gates are snapped, almost any wall picker
    #    looks correct, and a negative control against the real fix passes
    #    spuriously.
    HAND_DRAWN = {
        "start_gate": {"point_a": [345, 449], "point_b": [343, 506]},
        "end_gate": {"point_a": [636, 453], "point_b": [636, 507]},
    }
    saved = {tag: {k: before[tag][k] for k in ("point_a", "point_b")}
             for tag in HAND_DRAWN}
    try:
        tr2 = api("GET", "/api/trackers")["trackers"]
        m2 = [t for t in tr2 if t["name"] == NAME][0]
        for tag, pts in HAND_DRAWN.items():
            m2[tag].update(pts)
        api("PUT", "/api/trackers", {"trackers": tr2})
        hand_quads, _ = quads_from_ws(ws_url, NAME, 8)
        check("hand-drawn gates still produce a quad", len(hand_quads) >= 4,
              f"got {len(hand_quads)}")
        # Recalibrating from deliberately hand-drawn gates MUST rewrite them.
        # (This is the re-runnable form of the "was rewritten" assertion: on a
        # second run the gates are already snapped, so comparing against the
        # previous state would pass vacuously.)
        res = api("POST", f"/api/trackers/{NAME}/recalibrate?snap=true")
        snapped = get_tracker()
        for tag in HAND_DRAWN:
            check(f"recalibrate rewrites the hand-drawn {tag}",
                  snapped[tag]["point_a"] != HAND_DRAWN[tag]["point_a"]
                  or snapped[tag]["point_b"] != HAND_DRAWN[tag]["point_b"],
                  f"{snapped[tag]['point_a']} vs {HAND_DRAWN[tag]['point_a']}")
        check("recalibrate from hand-drawn gates snapped them",
              res.get("snapped") is True)
        check("snapped-from-hand-drawn gates are equal length",
              abs(gate_len(snapped["start_gate"]) - gate_len(snapped["end_gate"])) <= 2.0,
              f"start {gate_len(snapped['start_gate']):.1f}px "
              f"end {gate_len(snapped['end_gate']):.1f}px")
        if hand_quads:
            hw = [edge(q, 0, 1) for q in hand_quads]
            he = [edge(q, 3, 2) for q in hand_quads]
            delta = max(abs(a - b) for a, b in zip(hw, he))
            check("HAND-DRAWN gates: the quad is still a rectangle", delta <= 2.0,
                  f"start {min(hw):.0f}-{max(hw):.0f}px, end {min(he):.0f}-{max(he):.0f}px, "
                  f"delta {delta:.1f}px (the old code gave 66 vs 42)")
            check("HAND-DRAWN gates: the quad is narrower than the drawn gates",
                  max(hw) < gate_len(HAND_DRAWN["start_gate"]) - 10,
                  f"quad {max(hw):.0f}px vs drawn gate 57px")
    finally:
        tr3 = api("GET", "/api/trackers")["trackers"]
        m3 = [t for t in tr3 if t["name"] == NAME][0]
        for tag, pts in saved.items():
            m3[tag]["point_a"] = pts["point_a"]
            m3[tag]["point_b"] = pts["point_b"]
        api("PUT", "/api/trackers", {"trackers": tr3})

    # ── 3c. the gates must BE the channel's edges, not the hand-drawn lines ──
    # A FRESH quad, taken here: several recalibrates have run since the one
    # captured at the top of the run, so comparing against that stale quad
    # would fail for reasons that have nothing to do with the gates.
    fresh, _ = quads_from_ws(ws_url, NAME, 4)
    quad = fresh[0] if fresh else None
    t3 = get_tracker()
    if quad:
        for tag, (i, j) in (("start_gate", (0, 1)), ("end_gate", (3, 2))):
            gate = t3[tag]
            d0 = math.hypot(gate["point_a"][0] - quad[i][0], gate["point_a"][1] - quad[i][1])
            d1 = math.hypot(gate["point_b"][0] - quad[j][0], gate["point_b"][1] - quad[j][1])
            check(f"{tag} IS the channel edge, not the drawn line", max(d0, d1) <= 1.0,
                  f"start gate is {max(d0, d1):.2f}px from the quad edge")
        check("gates are as long as the channel, not as long as the draw",
              abs(gate_len(t3["start_gate"]) - edge(quad, 0, 1)) <= 2.0,
              f"gate {gate_len(t3['start_gate']):.1f}px vs quad edge {edge(quad, 0, 1):.1f}px")

    # ── 3d. a second recalibrate still yields a rectangle ──
    again = api("POST", f"/api/trackers/{NAME}/recalibrate?snap=true")
    t2 = get_tracker()
    check("second recalibrate still found a channel", again.get("snapped") is True)
    check("gates stay equal-length after a second recalibrate",
          abs(gate_len(t2["start_gate"]) - gate_len(t2["end_gate"])) <= 2.0,
          f"start {gate_len(t2['start_gate']):.1f}px end {gate_len(t2['end_gate']):.1f}px")
    api("PUT", "/api/trackers", {"trackers": api("GET", "/api/trackers")["trackers"]})


def gate_len(gate):
    (ax, ay), (bx, by) = gate["point_a"], gate["point_b"]
    return math.hypot(ax - bx, ay - by)


def gate_tilt(gate):
    (ax, ay), (bx, by) = gate["point_a"], gate["point_b"]
    return abs(math.degrees(math.atan2(bx - ax, by - ay)))


def check_frontend():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(BASE, wait_until="domcontentloaded")
        # The tracker set as it stands before this run does anything. Later
        # checks compare against this rather than assuming one tracker.
        before_names = [t["name"] for t in
                        api("GET", "/api/trackers").get("trackers", [])]
        page.click('.mini-tab[data-pane="trackers"]')
        page.wait_for_timeout(800)
        page.click(f'#trackers-list .pane-item:has-text("{NAME}")')
        page.wait_for_timeout(700)
        check("Recalibrate button is present for an array tracker",
              page.locator("#btn-trk-recalibrate").is_visible())

        box = page.locator("#draw-canvas").bounding_box()
        cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2

        def overlay_pixels():
            return page.evaluate("""() => {
                const c = document.getElementById('draw-canvas');
                const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
                let red = 0, blue = 0, green = 0, orange = 0;
                for (let i = 0; i < d.length; i += 4) {
                    const [r, g, b, a] = [d[i], d[i + 1], d[i + 2], d[i + 3]];
                    if (a < 40) continue;
                    if (r > 150 && g < 110 && b < 110) red++;          // #f33 gate at rest
                    if (b > 150 && b > r + 40 && g > r) blue++;        // channel quad
                    if (g > 150 && g > r + 60 && g > b + 60) green++;  // flashed gate
                    if (r > 150 && g > 90 && b < 90) orange++;         // #f80 rubber band
                }
                return { red, blue, green, orange };
            }""")

        idle = overlay_pixels()
        check("channel quad is drawn on the canvas", idle["blue"] > 20, str(idle))
        check("gates are drawn at rest", idle["red"] > 20, str(idle))

        # 4/5/6 must be exercised with a gate draw ARMED, because that is the
        # only state where they matter:
        #   - the persistent start-gate preview is only visible when creating a
        #     NEW array (an existing tracker already draws its gates, so the
        #     preview would be invisible and the check vacuous);
        #   - the Ctrl override is a no-op unless a draw is armed, because an
        #     unarmed click already pans.
        # So: create a throwaway array, draw its start gate, and work from there.
        page.click("#btn-tracker-add")
        page.wait_for_timeout(200)
        page.click('#tracker-add-menu [data-new-tracker="array"]')
        page.wait_for_timeout(300)
        check("array creation arms a gate draw",
              page.evaluate("() => document.body.style.cursor !== 'wait'"))

        # Draw the start gate: two clicks across the channel.
        page.mouse.move(cx - 120, cy - 30)
        page.mouse.down(); page.mouse.up()
        page.wait_for_timeout(200)
        page.mouse.move(cx - 120, cy + 30)
        page.mouse.down(); page.mouse.up()
        page.wait_for_timeout(500)
        after_start = overlay_pixels()
        check("the placed start gate stays on the canvas while drawing the end gate",
              after_start["green"] > 20,
              f"expected the dashed green start-gate preview, got {after_start}")

        # 5. Ctrl+drag pans and places nothing. Panning is only meaningful above
        # 1:1 (clampPan pins a 1:1 view and startPan refuses), so zoom in first.
        page.mouse.move(cx, cy)
        page.mouse.wheel(0, -600)
        page.wait_for_timeout(400)
        before_pan = page.evaluate("() => document.getElementById('zoomer').style.transform")
        page.keyboard.down("Control")
        page.mouse.move(cx, cy)
        page.mouse.down()
        page.mouse.move(cx + 90, cy + 40, steps=6)
        page.mouse.up()
        page.keyboard.up("Control")
        page.wait_for_timeout(300)
        after_pan = page.evaluate("() => document.getElementById('zoomer').style.transform")
        check("Ctrl+drag pans the view while a gate draw is armed",
              before_pan != after_pan, f"{before_pan!r} -> {after_pan!r}")
        still = overlay_pixels()
        check("Ctrl+drag placed no gate point", still["green"] > 20, str(still))

        # 6. Escape cancels the whole array draw and creates nothing
        page.keyboard.press("Escape")
        page.wait_for_timeout(500)
        names = [t["name"] for t in api("GET", "/api/trackers").get("trackers", [])]
        # Compare against what existed BEFORE the draw, not against a hard-coded
        # count. The old `len(names) == 1` assumed a single-tracker install, so
        # adding a second tracker of any kind failed a test about cancellation —
        # it never actually checked that the ESCAPE was what mattered.
        check("Escape cancels the array draw and creates no tracker",
              not any(n.startswith("Array") for n in names)
              and set(names) == set(before_names),
              f"trackers before: {sorted(before_names)} now: {sorted(names)}")
        # Tidy up: an escape may still have left an arm; clear it.
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)

        check("no page errors during the whole run", not errors, "; ".join(errors[:3]))
        browser.close()


def check_offline_geometry():
    """Shell out to the venv-python geometry test.

    The live telemetry sampling above is too weak on its own to catch the
    wall-bracketing regression — it can sample only the frames that happen to
    work. This runs the property over a fixed set of frames instead.
    """
    import os
    import subprocess
    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(here, "phase11_wall_geometry.py")
    root = os.path.dirname(here)
    venv = os.path.expanduser("~/.venvs/maldi-web/bin/python")
    if not os.path.exists(script) or not os.path.exists(venv):
        print("skip: offline geometry test not available")
        return
    proc = subprocess.run([venv, script], cwd=root, capture_output=True, text=True, timeout=300)
    for line in proc.stdout.splitlines():
        print("  " + line)
    check("deterministic wall-geometry property test", proc.returncode == 0,
          proc.stderr.strip()[-200:])


def main():
    before = get_tracker()
    if before is None:
        print(f"no tracker named {NAME!r}; create it first")
        sys.exit(2)
    if before.get("type") != "array":
        print(f"tracker {NAME!r} is not an array tracker")
        sys.exit(2)
    # Snapshot the WHOLE list: this check redraws gates, flips thresholds and
    # (in the browser half) drives the real gate-drawing UI, which can create a
    # tracker. Without a full restore a failed run leaves the operator's
    # trackers.json modified — which it did, renaming `test` to `Array1`.
    snapshot = api("GET", "/api/trackers").get("trackers", [])
    print(f"gates before: start {before['start_gate']['point_a']}..{before['start_gate']['point_b']}"
          f"  end {before['end_gate']['point_a']}..{before['end_gate']['point_b']}")
    ws_url = BASE.replace("http://", "ws://").replace("https://", "wss://") + "/ws/trackers"
    try:
        check_backend(ws_url, before)
        check_offline_geometry()
        check_frontend()
    finally:
        api("PUT", "/api/trackers", {"trackers": snapshot})
    print(f"\n{_checks - len(_failed)}/{_checks} passed")
    if _failed:
        print("failed: " + ", ".join(_failed))
        sys.exit(1)


if __name__ == "__main__":
    main()

