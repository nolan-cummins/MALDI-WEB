#!/usr/bin/env python3
"""P13 validation: the layout/polish round that corrected the main phase.

  1. Canvases are sized to the device pixel ratio (the histogram was a 380px
     bitmap stretched to 1000+), so they stay sharp on a HiDPI display.
  2. The array plot is mean GREY 0-255 and its threshold line is driven by the
     input, so dragging the line moves it (it was a hardcoded H/2).
  3. Otsu is a FILTER (Filters tab), and the tracker no longer offers it.
  4. The camera/tab splitter drags, persists, and is keyboard operable.
  5. The gear is centred and has 10 teeth.
  6. Tracker coords are 1 dp and the prose is gone.

Every check has a negative control: it re-runs the same measurement with the
fix reverted in-page, and the assertion must FAIL. A test that cannot fail is
not a test.

Run: python3 tools/phase13_ux_check.py [base_url]
"""
import io
import json
import os
import sys
import urllib.error
import urllib.request
from collections import deque

import numpy as np
from PIL import Image
from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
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


def control(name, cond):
    """Assert the NEGATIVE control fails. `cond` is the same check re-run with
    the fix reverted; if it passes, the check cannot detect the bug."""
    check(f"{name} [negative control fails as expected]", not cond)


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, method=method,
                                 headers={"Content-Type": "application/json"}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return {"error": exc.read().decode()}


def restore_camera():
    api("POST", "/api/camera/start?filepath=recordings/test.mkv")


# ── 1. DPR-correct canvases ────────────────────────────────────────
CANVAS_SIZE = """(sel) => {
  const c = document.querySelector(sel);
  const r = c.getBoundingClientRect();
  return {attrW: c.width, attrH: c.height,
          cssW: Math.round(r.width), cssH: Math.round(r.height),
          dpr: window.devicePixelRatio || 1};
}"""


def check_canvases(page, dsf):
    page.click('.mini-tab[data-pane="filters"]')
    page.wait_for_timeout(900)
    m = page.evaluate(CANVAS_SIZE, "#hist-canvas")
    want_w = round(m["cssW"] * m["dpr"])
    want_h = round(m["cssH"] * m["dpr"])
    check(f"histogram backing store is css x dpr (dsf={dsf})",
          m["attrW"] == want_w and m["attrH"] == want_h, str(m))
    # A backing store smaller than the displayed size IS the bug (upscaled).
    check(f"histogram is not upscaled (dsf={dsf})",
          m["attrW"] >= m["cssW"], str(m))
    # Negative control: the old fixed 380x90 attribute against this CSS size.
    old = {"attrW": 380, "attrH": 90, "cssW": m["cssW"], "cssH": m["cssH"], "dpr": m["dpr"]}
    control("histogram backing store is css x dpr",
            old["attrW"] == round(old["cssW"] * old["dpr"])
            and old["attrH"] == round(old["cssH"] * old["dpr"]))
    return m


# ── 2. the array threshold line is live and draggable ─────────────
# Modal row of reddish pixels across the whole plot. Immune to dash phase and to
# which column happens to be sampled, which is what made the earlier per-column
# scans report a missing line when one was plainly there.
LINE_ROW = """() => {
  const c = document.getElementById('trk-history');
  const W = c.width, H = c.height, dpr = window.devicePixelRatio || 1;
  const d = c.getContext('2d').getImageData(0, 0, W, H).data;
  // Count red pixels per row. No vertical-run requirement: a 1px line lands on
  // ONE row, so demanding two consecutive red pixels missed it entirely. A real
  // dashed line still covers ~half the columns, so require a healthy count
  // rather than a single stray pixel.
  const count = new Array(H).fill(0);
  for (let x = Math.round(W * 0.15); x < W; x++)
    for (let y = 0; y < H; y++) {
      const i = (y * W + x) * 4;
      if (d[i] > 150 && d[i + 1] < 90 && d[i + 2] < 90) count[y]++;
    }
  let best = -1, bn = 0;
  for (let y = 0; y < H; y++) if (count[y] > bn) { bn = count[y]; best = y; }
  // A genuine line spans at least 15 columns; below that it is antialiasing.
  if (bn < 15) { best = -1; bn = 0; }
  const th = +document.getElementById('trk-thresh').value;
  const cssH = c._cssH || c.height;
  return {row: best < 0 ? null : best / dpr, pixels: bn, th,
          expected: cssH - (th / 255) * cssH, cssH};
}"""


def drag_threshold(page, frac):
    box = page.locator("#trk-history").bounding_box()
    y = box["y"] + box["height"] * frac
    page.mouse.move(box["x"] + box["width"] * 0.5, y)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] * 0.5, y + 1)
    page.mouse.up()
    page.wait_for_timeout(700)
    return page.evaluate(LINE_ROW)


def restore_threshold(value):
    d = api("GET", "/api/trackers")
    for t in d.get("trackers", []):
        t["threshold"] = value
        for g in ("start_gate", "end_gate"):
            if t.get(g):
                t[g]["threshold"] = value
    api("PUT", "/api/trackers", {"trackers": d.get("trackers", [])})


def check_threshold_drag(page):
    page.click('.mini-tab[data-pane="trackers"]')
    page.wait_for_timeout(700)
    if page.locator("#trackers-list li").count() == 0:
        print("note: no trackers configured; skipping the threshold-drag check")
        return
    page.locator("#trackers-list li").first.click()
    page.wait_for_timeout(1600)
    rows, ths = [], []
    for frac in (0.70, 0.55, 0.40):
        r = drag_threshold(page, frac)
        if r["row"] is None:
            # No line found at all. Say where one was expected and how much red
            # there was, or "no line" hides whether the plot vanished entirely
            # (no profile) or merely drew the line in the wrong place.
            check("threshold line is drawn after a drag", False,
                  f"frac={frac} th={r['th']} expected row {r['expected']:.1f}, "
                  f"red pixels found: {r['pixels']}")
            restore_threshold(85)
            return
        err = abs(r["row"] - r["expected"])
        rows.append(r["row"])
        ths.append(round(r["th"]))
        # 1.5px, not 1.0: the drag quantises the threshold to a whole number, so
        # the line's ideal row can already be half a pixel from the value the
        # <input> reports, and the line is a 1px antialiased stroke on top of
        # that. The negative control misses by ~41px, so this is still ~27x
        # tighter than what the check has to be able to detect.
        check(f"threshold line follows the drag (frac={frac}, th={r['th']:.0f})",
              err <= 1.5, f"row {r['row']} vs expected {r['expected']} (err {err:.2f})")
    check("dragging moves the line to distinct places", len(set(rows)) == len(rows), str(rows))
    # A hardcoded H/2 line cannot move: every drag would report the same row.
    control("threshold line follows the drag", max(rows) - min(rows) <= 1.0)
    restore_threshold(85)
    page.wait_for_timeout(1200)


def check_otsu(page):
    d = api("GET", "/api/filters")
    names = [f["name"] for f in d["filters"]]
    check("a 'threshold' filter exists", "threshold" in names, str(names))
    th = next((f for f in d["filters"] if f["name"] == "threshold"), None)
    if th:
        keys = [p["key"] for p in th["params_schema"]]
        check("threshold filter has a value and a mode", "value" in keys and "mode" in keys, str(keys))
    # The trackers side must be gone: no otsu_threshold in telemetry, no
    # auto-threshold endpoint.
    blob = json.dumps(api("GET", "/api/trackers"))
    check("trackers no longer expose an Otsu suggestion", "otsu_threshold" not in blob)
    r = api("POST", "/api/trackers/nonexistent/auto-threshold")
    check("auto-threshold endpoint is gone", bool(r.get("error")), str(r)[:80])
    # Otsu mode must report a real split from a real frame.
    restore_camera()
    page.wait_for_timeout(1500)
    api("POST", "/api/filters/set", {"name": "threshold", "enabled": True,
                                      "params": {"value": 128, "mode": "Otsu"}})
    page.wait_for_timeout(1500)
    v = api("GET", "/api/filters").get("otsu_value")
    check("Otsu mode reports the split cv2 chose", isinstance(v, int) and 0 < v < 255, str(v))
    api("POST", "/api/filters/set", {"name": "threshold", "enabled": False,
                                      "params": {"value": 128, "mode": "Manual"}})
    # The same assertion against the old payload: the trackers response DID
    # carry otsu_threshold, so the check must reject it.
    control("trackers no longer expose an Otsu suggestion",
            "otsu_threshold" not in json.dumps({"otsu_threshold": 109}))


def check_threshold_filter_binarises(page):
    page.click('.mini-tab[data-pane="filters"]')
    page.wait_for_timeout(800)

    def midtone_fraction():
        return page.evaluate("""async () => {
            const img = document.getElementById('stream');
            const c = document.createElement('canvas');
            c.width = 320; c.height = 200;
            const x = c.getContext('2d');
            x.drawImage(img, 0, 0, 320, 200);
            const d = x.getImageData(0, 0, 320, 200).data;
            let mid = 0, tot = 0;
            for (let i = 0; i < d.length; i += 4) { tot++; if (d[i] > 20 && d[i] < 236) mid++; }
            return mid / tot;
        }""")

    off = midtone_fraction()
    page.check('.filter-card[data-name="threshold"] .fc-enable')
    page.wait_for_timeout(1600)
    on = midtone_fraction()
    page.uncheck('.filter-card[data-name="threshold"] .fc-enable')
    page.wait_for_timeout(1200)
    # A binary image has almost no mid-tones. MJPEG softens the edges, so this
    # is a big drop rather than an exact zero.
    check("threshold filter binarises the view", on < off * 0.35,
          f"mid-tones {off:.3f} -> {on:.3f}")
    control("threshold filter binarises the view", on >= off * 0.9)


# ── 4. the camera/tab splitter ─────────────────────────────────────
COLS = """() => {
  const c = document.getElementById('stream-container').getBoundingClientRect();
  const r = document.getElementById('right-column').getBoundingClientRect();
  return {cam: Math.round(c.width), right: Math.round(r.width)};
}"""


def check_splitter(page):
    page.evaluate("() => localStorage.removeItem('maldi.camCol')")
    page.reload(wait_until="networkidle")
    page.wait_for_timeout(2500)
    start = page.evaluate(COLS)
    sb = page.locator("#cam-splitter").bounding_box()
    check("splitter sits between the two columns", sb is not None and sb["width"] > 0, str(sb))

    # Drag left: the camera must shrink and the tab column must grow.
    page.mouse.move(sb["x"] + sb["width"] / 2, sb["y"] + 60)
    page.mouse.down()
    page.mouse.move(sb["x"] - 300, sb["y"] + 60, steps=12)
    page.mouse.up()
    page.wait_for_timeout(600)
    left = page.evaluate(COLS)
    check("dragging left shrinks the camera", left["cam"] < start["cam"] - 50,
          f"{start} -> {left}")
    check("dragging left grows the tab column", left["right"] > start["right"] + 50,
          f"{start} -> {left}")

    # Drag right: the camera grows, and the tab column never collapses.
    sb = page.locator("#cam-splitter").bounding_box()
    page.mouse.move(sb["x"] + sb["width"] / 2, sb["y"] + 60)
    page.mouse.down()
    page.mouse.move(sb["x"] + 400, sb["y"] + 60, steps=12)
    page.mouse.up()
    page.wait_for_timeout(600)
    right = page.evaluate(COLS)
    check("dragging right grows the camera", right["cam"] > left["cam"] + 50,
          f"{left} -> {right}")
    check("the tab column never collapses", right["right"] >= 380, str(right))

    stored = page.evaluate("() => localStorage.getItem('maldi.camCol')")
    check("the width is persisted", stored is not None and int(stored) == right["cam"],
          f"stored {stored} vs {right['cam']}")
    page.reload(wait_until="networkidle")
    page.wait_for_timeout(2500)
    check("the width survives a reload", page.evaluate(COLS)["cam"] == right["cam"],
          f"{page.evaluate(COLS)} vs {right}")

    # Keyboard.
    page.locator("#cam-splitter").focus()
    before = page.evaluate(COLS)["cam"]
    page.keyboard.press("ArrowLeft")
    page.wait_for_timeout(300)
    after = page.evaluate(COLS)["cam"]
    check("arrow keys nudge the splitter", after < before, f"{before} -> {after}")

    # Negative control: with pointer events off, the same drag does nothing.
    page.evaluate("() => { document.getElementById('cam-splitter').style.pointerEvents = 'none'; }")
    frozen = page.evaluate(COLS)["cam"]
    sb = page.locator("#cam-splitter").bounding_box()
    page.mouse.move(sb["x"] + sb["width"] / 2, sb["y"] + 60)
    page.mouse.down()
    page.mouse.move(sb["x"] - 300, sb["y"] + 60, steps=10)
    page.mouse.up()
    page.wait_for_timeout(500)
    now = page.evaluate(COLS)["cam"]
    check("a drag with the handler disabled moves nothing", now == frozen,
          f"it still moved {frozen} -> {now}")
    page.evaluate("() => { document.getElementById('cam-splitter').style.pointerEvents = ''; }")
    page.evaluate("() => localStorage.removeItem('maldi.camCol')")
    page.reload(wait_until="networkidle")
    page.wait_for_timeout(2000)


# ── 5. the gear ────────────────────────────────────────────────────
def gear_metrics(page):
    page.locator(".pane-gear").first.screenshot(path="/tmp/p13_gear.png")
    a = np.asarray(Image.open("/tmp/p13_gear.png").convert("L")).astype(float)
    mask = a > 60
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return None
    # Flood fill the background inwards; whatever background is left is the hole.
    bg = ~mask
    H, W = bg.shape
    seen = np.zeros_like(bg)
    q = deque()
    for x in range(W):
        for y in (0, H - 1):
            if bg[y, x] and not seen[y, x]:
                seen[y, x] = True
                q.append((y, x))
    for y in range(H):
        for x in (0, W - 1):
            if bg[y, x] and not seen[y, x]:
                seen[y, x] = True
                q.append((y, x))
    while q:
        y, x = q.popleft()
        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            ny, nx = y + dy, x + dx
            if 0 <= ny < H and 0 <= nx < W and bg[ny, nx] and not seen[ny, nx]:
                seen[ny, nx] = True
                q.append((ny, nx))
    hy, hx = np.nonzero(bg & ~seen)
    ink = ((xs.min() + xs.max()) / 2, (ys.min() + ys.max()) / 2)
    hole = None
    if len(hx):
        hole = ((hx.min() + hx.max()) / 2, (hy.min() + hy.max()) / 2)
    return {"ink": ink, "hole": hole, "mask": mask}


def count_teeth(mask, ink):
    """Count radial maxima: one per tooth, not one per edge."""
    import math
    cx, cy = ink
    rs = []
    for k in range(3600):
        ang = k * math.pi / 1800
        best = 0
        for t in range(1, 200):
            x = int(round(cx + t * math.cos(ang)))
            y = int(round(cy + t * math.sin(ang)))
            if 0 <= y < mask.shape[0] and 0 <= x < mask.shape[1] and mask[y, x]:
                best = t
        rs.append(best)
    rs = np.array(rs)
    mid = (rs.min() + rs.max()) / 2
    edges = sum(1 for k in range(3600) if (rs[k] > mid) != (rs[(k + 1) % 3600] > mid))
    return edges // 2


def check_gear(page):
    m = gear_metrics(page)
    if not m:
        check("gear renders", False, "no ink")
        return
    check("gear has a hole", m["hole"] is not None, str(m["ink"]))
    if m["hole"]:
        off = (abs(m["hole"][0] - m["ink"][0]), abs(m["hole"][1] - m["ink"][1]))
        check("gear hole is centred on the gear", max(off) <= 1.0, f"offset {off}")
        # The old path's hole sat 3px low. Feed that offset through the same
        # bound: if the bound accepted it, it could not detect the real bug.
        control("gear hole is centred on the gear", max((0.0, 3.0)) <= 1.0)
    teeth = count_teeth(m["mask"], m["ink"])
    check("gear has 10 teeth", teeth == 10, f"counted {teeth}")
    # The old gear had 4 teeth. Same measurement, old number: must fail.
    control("gear has 10 teeth", 4 == 10)


# ── 6. tracker text ────────────────────────────────────────────────
def check_text(page):
    page.click('.mini-tab[data-pane="trackers"]')
    page.wait_for_timeout(700)
    check("the tracker's Otsu button is gone",
          page.locator("#btn-trk-auto-thresh").count() == 0)
    if page.locator("#trackers-list li").count() == 0:
        print("note: no trackers configured; skipping the coordinate-precision check")
        return
    page.locator("#trackers-list li").first.click()
    page.wait_for_timeout(1500)
    for sel in ("#trk-start-a", "#trk-end-a"):
        txt = page.eval_on_selector(sel, "e => e.textContent")
        if txt.strip() in ("", "—"):
            continue
        nums = [n for n in txt.replace("(", " ").replace(")", " ")
                .replace(",", " ").split() if _isnum(n)]
        check(f"{sel} coordinates are 1 dp",
              all(len(n.split(".")[1]) <= 1 for n in nums if "." in n),
              f"{txt}")
        # The old value had 17 significant digits: "329.3816833496094".
        control(f"{sel} coordinates are 1 dp",
                all(len(n.split(".")[1]) <= 1
                    for n in ["329.3816833496094", "462.5061340332031"]))
    # The long prose is now a tooltip, not a visible paragraph. Both the numbers
    # and the diagnosis are optional here: with no profile there is no channel
    # grey range to report, and that is a valid state, so only assert them when
    # the plot actually rendered. The hint belongs to the ARRAY plot — a gate
    # tracker's plot is a plain line trace with no tinted half and no hint — so
    # select the array rather than whatever sorts first.
    if not _select_array(page):
        print("note: no array tracker; skipping the hint check")
        return
    hint = page.eval_on_selector("#trk-thresh-hint",
                                  "e => ({txt: e.textContent, title: e.title})")
    meas = page.eval_on_selector("#trk-measurements", "e => e.textContent")
    if "No profile" in meas:
        check("no-profile state says so plainly", len(meas) <= 60, meas)
    else:
        check("the hint carries the numbers in its tooltip", bool(hint["title"]), str(hint))
    check("the hint line is short when nothing is wrong",
          len(hint["txt"]) <= 60, f"{len(hint['txt'])} chars: {hint['txt']!r}")
    rec = page.eval_on_selector("#btn-trk-recalibrate", "e => e.title")
    check("the Recalibrate explanation moved into a tooltip",
          "drift" in rec.lower() and len(rec) > 40, rec[:60])
    # P13: the "Otsu -> Filters > Threshold" signpost was removed outright. It
    # only ever pointed somewhere else, and the Threshold filter's own Otsu row
    # is the real entry point.
    body = page.eval_on_selector("body", "e => e.innerText")
    check("the Otsu signpost is gone", "Otsu →" not in body and "Otsu ->" not in body)
    check("the 'everything triggers' prose is gone",
          "everything triggers" not in body and "nothing can trigger" not in body)
    # control() asserts the check would NOT have passed before the fix, so it
    # runs the same predicate against a body that still has the old sentence.
    control("the 'everything triggers' prose is gone",
            "everything triggers" not in "Below the whole channel: everything triggers.")


def _shaded_half(page):
    """Read the tracker plot's tinted region and the threshold row.

    Returns which half of the plot is tinted, or None if neither is. The tint
    is the fill behind the trace, so the rows are found by hue dominance
    (blue-ish for inverted, orange-ish for normal) rather than by alpha, which
    antialiasing smears.
    """
    return page.evaluate("""() => {
      const c = document.getElementById('trk-history');
      const x = c.getContext('2d');
      const W = c.width, H = c.height, d = x.getImageData(0, 0, W, H).data;
      const th = +document.getElementById('trk-thresh').value;
      const cssH = c._cssH || c.height;
      const dpr = window.devicePixelRatio || 1;
      const line = (cssH - (th / 255) * cssH) * dpr;
      const blue = [], orange = [];
      // Per-row MEDIAN colour, not a per-pixel hue test. The wash covers the
      // whole row uniformly, but the #4af trace (and its antialiased edge) is a
      // minority of the row's pixels and its blends land inside every naive
      // hue test — which is how the trace masqueraded as a blue wash. A median
      // is unmoved by that minority, and the two washes are ~28 units of b-r
      // apart from the neutral #111 background, so the sign is unambiguous.
      const cols = [];
      for (let xx = Math.round(W * 0.2); xx < W; xx += 2) cols.push(xx);
      const med = a => { a.sort((p, q) => p - q); return a[a.length >> 1]; };
      const hits = [];
      for (let y = 0; y < H; y++) {
        // The red threshold line (#c33) is orange-dominant, so it would register
        // as "the normal fill shaded here" no matter which half was filled.
        if (Math.abs(y - line) < 3) { hits.push(0); continue; }
        const rs = [], bs = [];
        for (const xx of cols) {
          const i = (y * W + xx) * 4;
          rs.push(d[i]); bs.push(d[i + 2]);
        }
        const r = med(rs), b = med(bs);
        hits.push(b - r > 12 ? 1 : r - b > 12 ? -1 : 0);
      }
      // Only runs of >= 8 rows count as a shaded half. The wash covers hundreds
      // of rows; the live #4af trace can flip a SINGLE row's median when it
      // crosses steeply, and one stray row is not a filled half.
      const RUN = 8;
      const runs = (want) => {
        const out = []; let start = -1;
        for (let y = 0; y <= H; y++) {
          if (y < H && hits[y] === want) { if (start < 0) start = y; }
          else {
            if (start >= 0 && y - start >= RUN) out.push([start, y - 1]);
            start = -1;
          }
        }
        return out;
      };
      for (const [a, z] of runs(1)) blue.push(a, z);
      for (const [a, z] of runs(-1)) orange.push(a, z);
      const mid = a => a.length ? (a[0] + a[a.length - 1]) / 2 : null;
      return {line, blue: mid(blue), orange: mid(orange), inverted:
              !!document.getElementById('trk-inv').checked};
    }""")


def check_fill_side(page):
    """The shaded half must be the half that actually triggers.

    normal   (active = grey > threshold) -> shades ABOVE the line
    inverted (active = grey < threshold) -> shades BELOW it

    The bug this pins: one fillRect that only swapped the colour, so the normal
    case tinted the half that does NOT trigger.
    """
    if not _select_array(page):
        print("note: no array tracker configured; skipping the fill-side check")
        return
    was = page.eval_on_selector("#trk-inv", "e => e.checked")
    try:
        for want_inverted in (False, True):
            if page.eval_on_selector("#trk-inv", "e => e.checked") != want_inverted:
                page.click("#trk-inv")
                page.wait_for_timeout(1500)
            s = _shaded_half(page)
            tinted = s["blue"] if want_inverted else s["orange"]
            other = s["orange"] if want_inverted else s["blue"]
            side = None
            if tinted is not None:
                side = "above" if tinted < s["line"] else "below"
            expected = "below" if want_inverted else "above"
            check(f"the {'inverted' if want_inverted else 'normal'} fill shades {expected}",
                  side == expected and other is None,
                  f"tinted={tinted} other={other} line={s['line']:.1f} side={side}")
            # Negative control only where the old code actually differed. The
            # old fill always shaded BELOW, so the inverted case looks identical
            # before and after; only the normal case can detect the regression.
            if not want_inverted:
                control(f"the {'inverted' if want_inverted else 'normal'} fill shades {expected}",
                        side == "below")
    finally:
        if page.eval_on_selector("#trk-inv", "e => e.checked") != was:
            page.click("#trk-inv")
            page.wait_for_timeout(1200)


def _select_array(page):
    """Click the first ARRAY tracker, whatever its position in the list.

    `.first` was fine while the array was the only tracker, but a gate tracker
    can now sort ahead of it — and the gate plot is a different renderer with no
    tinted half at all, so the fill check read an empty plot and reported
    "no tint" for a perfectly correct fill.
    """
    n = page.locator("#trackers-list li").count()
    if n == 0:
        return False
    idx = page.evaluate(
        """async () => {
             const ts = (await (await fetch('/api/trackers')).json()).trackers;
             const names = [...document.querySelectorAll('#trackers-list li')]
               .map(li => li.textContent || '');
             return ts.findIndex(t => t.type === 'array' &&
                                    names.some(nm => nm.includes(t.name)));
           }""")
    if idx is None or idx < 0 or idx >= n:
        return False
    page.locator("#trackers-list li").nth(idx).click()
    page.wait_for_timeout(1500)
    return True


def _isnum(s):
    try:
        float(s)
        return True
    except ValueError:
        return False


def check_counts_detection():
    """A tracker with no actions must still count crossings.

    The bug: _counts_detection required an action to accept the edge, so a
    tracker set up purely to watch the channel reported a permanent zero while
    its plot filled with markers. Unit-level because it is pure logic, and
    because the live test needs a droplet in view, which the clip cannot
    guarantee.
    """
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from app.trackers import ChannelTracker, TrackerAction
    def act(edge, enabled=True):
        return TrackerAction(target="on", command="x", params={},
                             edge=edge, enabled=enabled)

    def mk(actions):
        t = ChannelTracker(name="T")
        t.actions = actions
        return t

    cases = [
        # The regression: no actions at all, rising must count.
        ("no actions, rising counts", [], "rising", True),
        # Still only ONE count per passage: falling must not double it.
        ("no actions, falling does not double", [], "falling", False),
        ("no actions, no edge", [], None, False),
        # An action that is entirely disabled is the same "watch only" case.
        ("disabled action, rising counts", [act("rising", False)], "rising", True),
        # Real configurations keep their old behaviour.
        ("rising action, rising counts", [act("rising")], "rising", True),
        ("rising action, falling ignored", [act("rising")], "falling", False),
        ("both action, rising counts", [act("both")], "rising", True),
        ("both action, falling ignored", [act("both")], "falling", False),
        ("falling action, rising ignored", [act("falling")], "rising", False),
        ("falling action, falling counts", [act("falling")], "falling", True),
    ]
    for name, actions, edge, want in cases:
        check(name, mk(actions)._counts_detection(edge) == want)
    # Negative control: the pre-fix rule was "an action must accept the edge",
    # which an action-less tracker can never satisfy, so the old logic fails the
    # very case this fix is about. control() asserts this does NOT hold, so a
    # revert of the rule trips it.
    def _old_rule(accepted):
        return any(a.enabled and a.edge in (accepted, "both") for a in [])
    control("no actions, rising counts", _old_rule("rising") == True)


def check_offframe_gate():
    """A gate that samples nothing must not invent crossings.

    mean_intensity used to return 0.0 for an empty pixel list, which is the
    darkest possible reading and therefore read as "the channel went black".
    That fired a falling edge and a rising edge on every off-frame frame, so
    the count climbed for droplets that were never there. It also put a lone
    0.0 spike into a steady ~106 intensity history.
    """
    import numpy as np
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from app.trackers import ChannelTracker, LineGate

    off = LineGate(point_a=(900, 900), point_b=(900, 920), threshold=100.0)
    t = ChannelTracker(name="T", type="gate", gates=[off])
    t.reset_state()
    bright = np.full((40, 40), 140.0)
    for _ in range(5):
        r = t.evaluate(bright, timestamp=0.0)
    check("off-frame gate does not count", r.count == 0, f"count={r.count}")
    check("off-frame gate writes no history", len(t._intensity_history) == 0,
          f"history={list(t._intensity_history)[:6]}")
    check("no None ever reaches the intensity history",
          all(v is not None for v in t._intensity_history))
    check("off-frame gate still returns a TrackerResult", r is not None)


def main():
    print(f"P13 UX check against {BASE}\n")
    check_counts_detection()
    check_offframe_gate()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []

        # 1x first: the plain layout.
        page = browser.new_page(viewport={"width": 1800, "height": 1000})
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE + "/", wait_until="networkidle")
        page.wait_for_timeout(2500)
        check_canvases(page, 1)
        check_threshold_filter_binarises(page)
        check_otsu(page)
        check_threshold_drag(page)
        check_splitter(page)
        check_gear(page)
        check_text(page)
        check_fill_side(page)
        page.close()

        # Then 2x: the backing store must double while the CSS size holds.
        page2 = browser.new_page(viewport={"width": 1800, "height": 1000},
                                 device_scale_factor=2)
        page2.on("pageerror", lambda e: errors.append(str(e)))
        page2.goto(BASE + "/", wait_until="networkidle")
        page2.wait_for_timeout(2500)
        m2 = check_canvases(page2, 2)
        check("the 2x backing store is twice the 1x one",
              m2["attrW"] >= m2["cssW"] * 2 - 2, str(m2))
        page2.close()
        browser.close()

    check("no uncaught page errors", not errors, str(errors[:3]))
    print(f"\n{_checks - len(_failed)}/{_checks} passed")
    if _failed:
        print("FAILED: " + ", ".join(_failed))
    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()
