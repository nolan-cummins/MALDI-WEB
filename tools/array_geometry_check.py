#!/usr/bin/env python3
"""Array tracker geometry, offline: the channel is the gates, as drawn.

An array's two gates make a four-sided polygon that is straightened into a
rectangle to read the profile. Locks down that nothing is detected on its own,
that the drag direction of either line does not matter, that a rotated channel
reads correctly, that a drawn-wrong pair fails cleanly instead of twisting, and
that a redraw (a PUT carrying a moved gate) takes effect at once.

Run: python tools/array_geometry_check.py
"""
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.trackers import ChannelTracker, LineGate, TrackerEngine

fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        fails.append(name)


H, W = 120, 300


def straight(drop_x=None, dw=16):
    """Horizontal channel, rows 40..79, bright liquid, one dark droplet."""
    img = np.full((H, W), 20, np.uint8)
    img[40:80, :] = 200
    if drop_x is not None:
        img[40:80, drop_x:drop_x + dw] = 20
    return img


def tracker(sa, sb, ea, eb):
    return ChannelTracker(name="A", type="array", enabled=True,
                          start_gate=LineGate(point_a=sa, point_b=sb, name="Start"),
                          end_gate=LineGate(point_a=ea, point_b=eb, name="End"), threshold=128)


TOP, BOT, X0, X1 = 40.0, 79.0, 30.0, 270.0

# ── 1. nothing is detected unless asked ─────────────────────────────────────
t = tracker((X0, TOP), (X0, BOT), (X1, TOP), (X1, BOT))
for k in range(20):
    t.evaluate(straight(60 + 5 * k), frame_idx=k, timestamp=k * 0.01)
check("no wall detection ran while tracking", t._wall_detections == 0 and t._wall_cache is None,
      (t._wall_detections, t._wall_cache))
check("the gates were never rewritten",
      t.start_gate.point_a == (X0, TOP) and t.end_gate.point_b == (X1, BOT), t.start_gate.point_a)
check("the outline is the four drawn corners",
      sorted(map(tuple, t._quad)) == sorted([(X0, TOP), (X0, BOT), (X1, TOP), (X1, BOT)]), t._quad)
check("it counted the droplet", t._count == 1, t._count)

# ── 2. which way either line was dragged does not matter ────────────────────
profiles, quads = [], []
for flip_s in (False, True):
    for flip_e in (False, True):
        sa, sb = ((X0, BOT), (X0, TOP)) if flip_s else ((X0, TOP), (X0, BOT))
        ea, eb = ((X1, BOT), (X1, TOP)) if flip_e else ((X1, TOP), (X1, BOT))
        tr = tracker(sa, sb, ea, eb)
        tr.evaluate(straight(100), frame_idx=0, timestamp=0.0)
        profiles.append(np.array(tr._raw_profile))
        quads.append(tr._quad)
check("all four drag combinations read the same profile",
      all(np.allclose(p, profiles[0], atol=0.5) for p in profiles),
      [float(np.abs(p - profiles[0]).max()) for p in profiles])
# a twisted quad (bow-tie) would put the droplet's dip nowhere near its true place
dip = np.flatnonzero(profiles[0] < 128)
check("the droplet is where it was drawn (profile x = 100 - 30 .. +16)",
      dip.size and abs(dip.min() - 70) <= 1 and abs(dip.max() - 85) <= 1, (dip.min(), dip.max()) if dip.size else None)
check("every combination gives the same convex quad",
      all(sorted(map(tuple, q)) == sorted(map(tuple, quads[0])) for q in quads))

# ── 3. a rotated channel, gates drawn across it ─────────────────────────────
ang = np.deg2rad(25.0)
d = np.array([np.cos(ang), np.sin(ang)])           # flow direction
n = np.array([-d[1], d[0]])                        # across the channel
c0 = np.array([60.0, 60.0])
half = 19.5                                         # 40 px wide channel


def rotated(drop_s):
    img = np.full((220, 330), 20, np.uint8)
    L = 200.0
    corners = np.array([c0 - n * half, c0 + n * half, c0 + n * half + d * L, c0 - n * half + d * L])
    cv2.fillPoly(img, [np.round(corners).astype(np.int32)], 200)
    if drop_s is not None:
        a = c0 + d * drop_s
        quad = np.array([a - n * half, a + n * half, a + n * half + d * 14, a - n * half + d * 14])
        cv2.fillPoly(img, [np.round(quad).astype(np.int32)], 20)
    return img


s0, e0 = c0, c0 + d * 190
t = tracker(tuple(s0 - n * half), tuple(s0 + n * half), tuple(e0 + n * half), tuple(e0 - n * half))
t.evaluate(rotated(80.0), frame_idx=0, timestamp=0.0)
prof = np.array(t._raw_profile)
dip = np.flatnonzero(prof < 128)
check("rotated channel: length is the gate separation", abs(len(prof) - 190) <= 1, len(prof))
check("rotated channel: droplet found at the right place and size",
      dip.size > 0 and abs(dip.min() - 80) <= 2 and abs((dip.max() - dip.min() + 1) - 14) <= 2,
      (dip.min(), dip.max()) if dip.size else None)

# ── 4. a trapezoid: the gates need not be the same length ───────────────────
t = tracker((X0, TOP + 5), (X0, BOT - 5), (X1, TOP), (X1, BOT))
t.evaluate(straight(100), frame_idx=0, timestamp=0.0)
check("different gate lengths still make a rectified strip",
      t._quad and len(t._raw_profile) == 240, (len(t._raw_profile) if t._raw_profile else None))

# ── 5. lines that cannot bound a channel fail cleanly ───────────────────────
for label, args in (
        ("crossing lines", ((X0, TOP), (X0, BOT), (X1, BOT), (X1, TOP))),   # end gate swapped = a bow-tie only if not oriented
        ("a gate a pixel long", ((X0, 60.0), (X0, 61.0), (X1, TOP), (X1, BOT))),
        ("start and end on top of each other", ((X0, TOP), (X0, BOT), (X0 + 1, TOP), (X0 + 1, BOT)))):
    tr = tracker(*args)
    try:
        r = tr.evaluate(straight(100), frame_idx=0, timestamp=0.0)
        ok = True
    except Exception as exc:                                              # must never raise
        ok, r = False, exc
    check(f"{label}: evaluating does not raise", ok, r)
# genuine bow-tie: the lines really do cross
tr = tracker((X0, TOP), (X1, BOT), (X1, TOP), (X0, BOT))
tr.evaluate(straight(100), frame_idx=0, timestamp=0.0)
check("lines that cross give no geometry (and say so once)",
      not tr._quad and tr._geometry_reported is not None, (tr._quad, tr._geometry_reported))
tr = tracker((X0, 60.0), (X0, 61.0), (X1, TOP), (X1, BOT))
tr.evaluate(straight(100), frame_idx=0, timestamp=0.0)
check("a one-pixel gate gives no geometry", not tr._quad)

# ── 6. a redraw is a PUT with a moved gate, and it takes effect ─────────────
eng = TrackerEngine()
before = tracker((X0, TOP), (X0, BOT), (X1, TOP), (X1, BOT))
eng.add_tracker(before)
for k in range(5):
    eng.process(straight(), timestamp=k * 0.01)
dumped = eng.as_dict()
check("a saved array no longer carries an ROI", "roi" not in dumped[0], list(dumped[0]))
dumped[0]["start_gate"]["point_a"] = [90.0, TOP]            # the operator redraws the start gate
dumped[0]["start_gate"]["point_b"] = [90.0, BOT]
dumped[0]["roi"] = [[30.0, 60.0], [270.0, 60.0]]            # an old client still sending one
eng.load_dict(dumped)
for k in range(5):
    eng.process(straight(), timestamp=1 + k * 0.01)
tr = eng.get_tracker("A")
check("the redrawn start gate is where it was drawn", tr.start_gate.point_a == (90.0, TOP), tr.start_gate.point_a)
check("the outline follows the redrawn gate",
      sorted(round(x) for x, _ in tr._quad) == [90, 90, 270, 270], tr._quad)
check("and the strip is the new, shorter length", len(tr._raw_profile) == 180, len(tr._raw_profile))

# ── 7. Fit is explicit, optional, and a miss changes nothing ────────────────
wide = tracker((X0, 20.0), (X0, 100.0), (X1, 20.0), (X1, 100.0))      # overshoots both walls
img = straight(100)
wide.evaluate(img, frame_idx=0, timestamp=0.0)
check("overshooting gates are used as drawn until Fit", wide.start_gate.point_a == (X0, 20.0)
      and wide._wall_detections == 0)
ok = wide.snap_gates(img)
check("Fit tightens them to the walls", ok and abs(wide.start_gate.point_a[1] - wide.start_gate.point_b[1]) < 45,
      (wide.start_gate.point_a, wide.start_gate.point_b))
blank = np.full((H, W), 90, np.uint8)
keep = tracker((X0, 20.0), (X0, 100.0), (X1, 20.0), (X1, 100.0))
check("Fit on a featureless frame fails and leaves the gates alone",
      keep.snap_gates(blank) is False and keep.start_gate.point_a == (X0, 20.0))

print()
print("FAILED: " + ", ".join(fails) if fails else "all array geometry checks passed")
sys.exit(1 if fails else 0)
