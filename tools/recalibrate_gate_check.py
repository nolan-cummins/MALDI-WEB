#!/usr/bin/env python3
"""Regression: the array's Recalibrate button must be reachable and must work.

This is the check that should have existed first. The button sits inside
#trk-array-fields, which is hidden until a tracker is selected, and
loadTrackers() was only ever called from the mini-pane tab handler -- so the
tracker list was empty on load, no tracker was ever selected, the button was
never clickable, and pressing it made no request at all. It looked exactly like
a broken wall detector.

The failures it guards, all of which were real:

  1. The tracker list is populated on page load, with no tab click.
  2. Selecting Array3 reveals the array fields; the Recalibrate button is
     actually visible and not merely present in the DOM.
  3. Clicking it issues a request that completes.
  4. The API reports a real gate MOVEMENT, not a fallback that claims success.

Run: python3 tools/recalibrate_gate_check.py [base_url]
"""
import json
import sys
import urllib.request

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
ARRAY = "Array3"
_checks = 0
_failed = []


def check(name, cond, info=""):
    global _checks
    _checks += 1
    if not cond:
        _failed.append(name)
        print("FAIL: %s %s" % (name, info))
    else:
        print("ok: %s" % name)


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=20) as r:
        return json.loads(r.read().decode())


def tracker(name):
    return next((t for t in get("/api/trackers")["trackers"] if t["name"] == name), None)


def main():
    page_errors = []
    with sync_playwright() as pw:
        br = pw.chromium.launch()
        pg = br.new_page(viewport={"width": 1700, "height": 1100})
        pg.on("pageerror", lambda e: page_errors.append(str(e)))
        pg.goto(BASE, wait_until="load", timeout=20000)
        pg.wait_for_timeout(2500)

        # 1. the list loads by itself
        items = pg.query_selector_all("#trackers-list .pane-item[data-name]")
        check("tracker list populated on load without a tab click",
              len(items) > 0, "items=%d" % len(items))

        names = [(it.inner_text() or "").strip() for it in items]
        check("%s is in the list" % ARRAY, any(ARRAY in n for n in names), str(names))

        # 2. selecting the array reveals the array-only fields
        for it in items:
            if ARRAY in (it.inner_text() or ""):
                it.click()
                break
        else:
            check("%s is selectable" % ARRAY, False, "not found in list")
            print("0/%d checks passed" % _checks)
            return 1
        pg.wait_for_timeout(1200)

        state = pg.evaluate("""() => {
          const a = document.querySelector('#trk-array-fields');
          const l = document.querySelector('#trk-line-fields');
          const b = document.querySelector('#btn-trk-recalibrate');
          return {
            arrayHidden: a ? a.hidden : null,
            lineHidden: l ? l.hidden : null,
            btnVisible: b ? !!(b.offsetWidth || b.offsetHeight) : false,
          };
        }""")
        check("array fields shown for an array tracker", state["arrayHidden"] is False,
              str(state))
        check("line fields hidden for an array tracker", state["lineHidden"] is True,
              str(state))
        # The whole bug: present in the DOM but zero-size, so unclickable.
        check("Recalibrate button is genuinely visible, not just present",
              state["btnVisible"] is True, str(state))

        # 3/4. pressing it reaches the endpoint
        before = tracker(ARRAY)
        before_gates = (before["start_gate"]["point_a"], before["end_gate"]["point_a"])

        with pg.expect_response(lambda r: "recalibrate" in r.url, timeout=20000) as ri:
            pg.click("#btn-trk-recalibrate")
        resp = ri.value
        check("recalibrate request completes", resp.status == 200, "HTTP %d" % resp.status)
        body = json.loads(resp.text())
        check("endpoint reports an outcome", "snapped" in body, str(body)[:200])

        pg.wait_for_timeout(1500)
        after = tracker(ARRAY)
        after_gates = (after["start_gate"]["point_a"], after["end_gate"]["point_a"])

        if body.get("snapped"):
            check("gates actually moved", after_gates != before_gates,
                  "before=%s after=%s" % (before_gates, after_gates))
        else:
            # No live camera, so there is no frame to detect on. The old code
            # reported success here anyway, off the drawn-gates fallback, which
            # is what made this look broken. Honest refusal is correct.
            check("gates untouched when detection had no frame",
                  after_gates == before_gates,
                  "before=%s after=%s" % (before_gates, after_gates))
            check("endpoint does not claim success without a frame",
                  body.get("gates") is None, str(body)[:200])

        check("no page errors", not page_errors, str(page_errors[:3]))
        br.close()

    print("\n%d/%d checks passed" % (_checks - len(_failed), _checks))
    if _failed:
        print("FAILED: " + ", ".join(_failed))
        return 1
    print("recalibrate gate checks passed")
    return 0


def unit_checks():
    """snap_gates() must be honest on a synthetic frame, with no camera.

    The browser half can only prove the button is wired up. This half pins the
    contract: True only when walls were really found, and the gates must really
    move when they are.
    """
    import os
    import numpy as np
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from app.trackers import ChannelTracker  # noqa: E402
    def make_tracker():
        return ChannelTracker.from_dict({
            "name": "unit", "type": "array", "enabled": True,
            "start_gate": {"point_a": [304, 447], "point_b": [307, 521]},
            "end_gate": {"point_a": [632, 449], "point_b": [637, 533]},
        })

    # A channel with darker side walls and a textured interior. The walls matter:
    # adaptive thresholding compares each pixel to its LOCAL MEAN, so on a
    # uniform band with no darker edges the interior sits at the mean and the
    # detector sees a thin rim. Real frames have the dark walls, and this
    # synthetic keeps them so the check is testing the real shape.
    img = np.zeros((720, 1280), np.uint8)
    img[:, 295:305] = 90
    img[:, 305:355] = 210
    img[:, 355:365] = 90
    rng = np.random.default_rng(0)
    img = np.clip(img.astype(np.int16) + rng.normal(0, 12, img.shape),
                  0, 255).astype(np.uint8)
    empty = np.zeros((720, 1280), np.uint8)

    t = make_tracker()
    check("snap_gates returns False with no frame", t.snap_gates(None) is False)

    t = make_tracker()
    before = (tuple(t.start_gate.point_a), tuple(t.end_gate.point_a))
    ok = t.snap_gates(img)
    after = (tuple(t.start_gate.point_a), tuple(t.end_gate.point_a))
    check("snap_gates succeeds on a real channel", ok is True)
    check("walls found on a real channel move the gates", after != before,
          "before=%s after=%s" % (before, after))

    # The hit must not be re-detected on identical geometry, or the 100 fps
    # budget is gone.
    t2 = make_tracker()
    t2.snap_gates(img)
    n1 = t2._wall_detections
    for _ in range(5):
        t2._channel_corners(img)
    check("a wall hit is cached, not re-detected every frame",
          t2._wall_detections == n1, "%d -> %d" % (n1, t2._wall_detections))

    # P7B INVERTED. This used to assert "a miss is not cached, so a later good
    # frame still works" -- which was the defect, not the contract. On a view
    # with no channel the miss repeated every frame at ~8 ms each, ~100x a
    # second, and that repeated call was the bottleneck. A miss is now terminal
    # and cached like a hit; only Recalibrate re-arms it.
    t3 = make_tracker()
    check("snap_gates returns False on a featureless frame",
          t3.snap_gates(empty) is False)
    before = t3._wall_detections
    for _ in range(50):
        t3._channel_corners(empty)
    check("a miss is cached, so it does not repeat every frame",
          t3._wall_detections == before,
          "%d -> %d" % (before, t3._wall_detections))
    # ...and Recalibrate is the way out, which is the whole point of it.
    check("Recalibrate re-arms detection after a cached miss",
          t3.snap_gates(img) is True and t3._wall_detections > before,
          "%d detections after recalibrate" % t3._wall_detections)


if __name__ == "__main__":
    rc = main()
    print()
    unit_checks()
    bad = len(_failed)
    print("\n%d failed" % bad)
    sys.exit(1 if (rc or bad) else 0)
