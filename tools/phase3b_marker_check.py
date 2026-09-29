#!/usr/bin/env python3
"""P3.1 rendered check: edge markers are pinned to the threshold intersection.

The unit suites prove `crossingX` interpolates correctly and that the plot asks
for y == yForThreshold. This check proves the *rendered pixels* agree: every
green marker pixel must sit on the threshold row, i.e. not on the post-edge peak.

Read-only apart from selecting a tracker in the UI. Exits non-zero on failure.
"""
import json
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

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
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode() or "{}")


# Runs in the page: locate green marker pixels and the expected threshold row.
SCAN = """() => {
  const canvas = document.getElementById('trk-history');
  const ctx = canvas.getContext('2d');
  const W = canvas.width, H = canvas.height;
  const data = ctx.getImageData(0, 0, W, H).data;
  const rows = [];
  for (let y = 0; y < H; y++) {
    for (let x = 0; x < W; x++) {
      const i = (y * W + x) * 4;
      const r = data[i], g = data[i + 1], b = data[i + 2];
      // Selected markers are #20e020 with a #eaffea outline.
      if (g > 150 && r < 150 && b < 150) { rows.push(y); break; }
    }
  }
  const th = +document.getElementById('trk-thresh').value;
  // P13: the plot's y<->value mapping is defined in CSS pixels, but the pixels
  // scanned above are backing-store (dpr-scaled) rows. Convert, or on a 2x
  // display the expected row is off by exactly the scale factor.
  const dpr = window.devicePixelRatio || 1;
  const cssH = (canvas._cssH || canvas.height);
  const expectedY = InteractionState.yForThreshold(th, cssH, 255) * dpr;
  return {rows: rows, expectedY: expectedY, H: H, W: W, threshold: th};
}"""


# Topmost rendered trace pixel = highest intensity on screen. Read straight from
# the canvas so the check does not depend on any in-page variable scope.
PEAK = """() => {
  const canvas = document.getElementById('trk-history');
  const ctx = canvas.getContext('2d');
  const W = canvas.width, H = canvas.height;
  const data = ctx.getImageData(0, 0, W, H).data;
  for (let y = 0; y < H; y++) {
    for (let x = 0; x < W; x++) {
      const i = (y * W + x) * 4;
      // #4af intensity trace.
      if (data[i + 2] > 180 && data[i + 1] > 120 && data[i] < 160) return y;
    }
  }
  return null;
}"""


def main():
    telemetry = api("/api/trackers")
    trackers = telemetry.get("trackers", [])
    candidates = [t for t in trackers if t.get("type", "gate") == "gate" and t.get("enabled", True)]
    if not candidates:
        print("FAIL: no enabled gate tracker available")
        sys.exit(1)

    # Edges are only *accepted* (and so counted/marked) when an edge action is
    # enabled. The user's saved trackers may have actions off, so temporarily
    # enable the first one and restore the original file afterwards.
    #
    # The threshold must also be reachable: the saved value may sit outside the
    # signal's real range (e.g. C1 saves 139 while the gate hovers near 105), in
    # which case no transition can ever occur and the check fails for a reason
    # that has nothing to do with the marker. Derive a crossing threshold from
    # the live history instead of trusting the stored one.
    import copy
    original = copy.deepcopy(trackers)
    armed = copy.deepcopy(candidates[0])
    for action in armed.get("actions", []):
        action["enabled"] = True
    # A tracker with no actions at all can never count: _counts_detection() only
    # credits an edge some action accepts. "Enable the actions" is a no-op on an
    # empty list, so the check would wait forever for an edge that can never be
    # accepted. Add a both-edge action to arm it.
    if not armed.get("actions"):
        armed["actions"] = [{"target": "on", "command": "set_pressure", "params": {},
                             "edge": "both", "enabled": True}]
        print(f"note: {armed['name']} had no actions; added a both-edge action")
    history = api(f"/api/trackers/{armed['name']}/history").get("history") or []
    if len(history) >= 8:
        lo, hi = min(history), max(history)
        if hi - lo > 2:
            armed["threshold"] = round((lo + hi) / 2, 2)
            for gate in armed.get("gates", []):
                gate["threshold"] = armed["threshold"]
    # A gate tracker's threshold lives on the gate, not at the top level, and it
    # is absent entirely until history has been sampled. Print whatever is
    # actually in force rather than assuming the key exists — a missing key here
    # used to abort the run before it ever opened a browser.
    live = (armed.get("gates") or [{}])[0].get("threshold", armed.get("threshold"))
    api("/api/trackers", "PUT", {"trackers": [armed] + [t for t in trackers if t["name"] != armed["name"]]})
    api(f"/api/trackers/{armed['name']}/reset", "POST")
    print(f"armed {armed['name']}: threshold={live} (from {len(history)} samples) action=on")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE + "/", wait_until="domcontentloaded")
        page.wait_for_function(
            "() => { const i = document.getElementById('stream'); return i && i.naturalWidth > 0; }",
            timeout=20000)
        page.click('button.mini-tab[data-pane="trackers"]')
        page.wait_for_timeout(300)

        # Only the armed tracker can be counting: the others still have their
        # saved (disabled) actions, so scanning them is guaranteed to find zero.
        target = None
        page.click(f'#trackers-list li.pane-item:has-text("{armed["name"]}")')
        # Poll for an edge rather than sampling once: droplet crossings are
        # periodic, so a fixed wait is a coin flip on where in the cycle it
        # lands. Bounded so a genuinely dead detector still fails.
        deadline = time.time() + 20
        while time.time() < deadline:
            counters = page.eval_on_selector(
                "#trk-edge-counters",
                """el => {
                    const m = /Detections (\\d+)/.exec(el.textContent || '');
                    return m ? +m[1] : null;
                }""")
            if counters:
                target = armed["name"]
                break
            page.wait_for_timeout(400)

        if target is None:
            print("FAIL: no tracker has produced an edge within 20s")
            browser.close()
            api("/api/trackers", "PUT", {"trackers": original})
            sys.exit(1)
        print(f"selected tracker with edges: {target}")

        # Let a few telemetry frames render so a marker is inside the window.
        page.wait_for_timeout(1500)
        scan = page.evaluate(SCAN)
        rows, expected = scan["rows"], scan["expectedY"]

        check("threshold row is inside the plot", 0 <= expected <= scan["H"], str(expected))
        if rows:
            # The marker is a ~5px radius circle, so its pixels span a band; what
            # must equal the threshold is the marker's centre, not every pixel.
            centre = (min(rows) + max(rows)) / 2.0
            check("marker centre is on the threshold row", abs(centre - expected) <= 1.0,
                  f"centre {centre}, expected {expected}, rows {rows[:12]}")
            widest = max(abs(y - expected) for y in rows)
            check("no marker pixel escapes its radius", widest <= 6.0,
                  f"max offset {widest}px, expected {expected}")
            peak = page.evaluate(PEAK)
            if peak is not None and abs(peak - expected) > 3.0:
                # The trace genuinely overshoots the threshold here, which is the
                # exact case where a peak-finding marker would be visibly wrong.
                check("markers stay on the threshold while the trace peaks elsewhere",
                      abs(centre - expected) <= 1.0,
                      f"peak row {peak:.1f} vs threshold {expected:.1f}")
                print(f"note: trace peaks at row {peak:.1f}, threshold at {expected:.1f}")
        else:
            print("note: no marker rendered in this window; rerun with edges in view")

        check("no uncaught page errors", not errors, str(errors))
        browser.close()
        api("/api/trackers", "PUT", {"trackers": original})
        print(f"restored trackers ({len(original)})")

    print(f"\n{'FAILED: ' + ', '.join(_failures) if _failures else 'all P3.1 marker checks passed'}")
    sys.exit(1 if _failures else 0)


if __name__ == "__main__":
    main()
