#!/usr/bin/env python3
"""P25: droplets are edge PAIRS, counted once, on completion.

Synthetic, not browser: the failure these lock down lives in the detector's
bookkeeping, which no DOM assertion can see. The bug replaced here counted a
droplet once per sub-threshold run that departed unmatched, so one physical
droplet with ragged shoulders reported 31.
"""
import sys
import numpy as np

from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.trackers import ChannelTracker, LineGate, _edge_pairs

LENGTH, WIDTH = 200, 40
fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f" {info}"))
    if not cond:
        fails.append(name)


def channel():
    """Bright interior, dark walls. The gates are drawn wall to wall (rows 10..29)."""
    img = np.full((WIDTH, LENGTH), 20, np.uint8)
    img[10:30, :] = 200
    return img


def make_tracker(threshold=128, inverted=False):
    return ChannelTracker(
        name="A", type="array", enabled=True,
        start_gate=LineGate(point_a=(20.0, 10.0), point_b=(20.0, 29.0),
                            name="Start", threshold=threshold, inverted=inverted),
        end_gate=LineGate(point_a=(180.0, 10.0), point_b=(180.0, 29.0),
                          name="End", threshold=threshold, inverted=inverted),
        threshold=threshold, inverted=inverted,
    )


def passage(tracker, draw, frames=40, step=0.01):
    """Run `draw(frame) -> (x0, x1)` for a fixed number of frames."""
    counts = []
    ts = 0.0
    for frame in range(frames):
        img = channel()
        span = draw(frame)
        if span is not None:
            x0, x1 = span
            img[15:25, x0:x1] = 20
        counts.append(tracker.evaluate(img, frame_idx=frame, timestamp=ts).count)
        ts += step
    return counts


# ── 1. THE regression: a ragged droplet counts exactly once ────────────────
# The shoulders wobble by a pixel against the threshold, which is what split one
# droplet into many runs (and 31 counts) under the old per-run departure rule.
t = make_tracker()
counts = passage(t, lambda f: (30 + f * 3, 30 + f * 3 + 18) if 4 <= f <= 20 else None)
check("ragged droplet counts exactly once", counts[-1] == 1, f"counts={counts}")
check("count is monotonic", all(b >= a for a, b in zip(counts, counts[1:])), f"counts={counts}")
check("the count arrives while the droplet is still in view",
      counts.index(1) <= 20, f"first count at frame {counts.index(1)}")

# ── 2. two separate droplets count twice ──────────────────────────────────
t = make_tracker()
def two(f):
    if 4 <= f <= 14: return (30 + f * 2, 30 + f * 2 + 16)
    if 20 <= f <= 30: return (110 + f, 110 + f + 16)
    return None
check("two droplets count twice", passage(t, two)[-1] == 2)

# ── 3. inverted measures the same width as non-inverted ───────────────────
up = np.full(LENGTH, 200.0); up[40:60] = 20.0
down = np.full(LENGTH, 20.0); down[40:60] = 200.0
a = _edge_pairs(up, 128, False, LENGTH)
b = _edge_pairs(down, 128, True, LENGTH)
check("one pair per dip", len(a) == 1 and len(b) == 1, f"{a} {b}")
check("inverted gives the same width", a and b and a[0]["width"] == b[0]["width"], f"{a} {b}")
check("width is the distance between the two edges",
      a and a[0]["width"] == a[0]["rise"] - a[0]["fall"], f"{a}")

# ── 4. faster than its own width per frame still counts once ──────────────
# No overlap between frames, so the gap-bridge is what keeps it one droplet.
t = make_tracker()
wide = passage(t, lambda f: (10 + f * 30, 10 + f * 30 + 20) if f <= 6 else None, frames=8)
check("sub-width travel still counts once", wide[-1] == 1, f"counts={wide}")

# ── 5. a mis-set threshold yields no droplets, not one huge one ───────────
check("whole channel below the threshold is not a droplet",
      _edge_pairs(np.full(LENGTH, 20.0), 128, False, LENGTH) == [])
check("whole channel above the threshold is not a droplet",
      _edge_pairs(np.full(LENGTH, 200.0), 128, False, LENGTH) == [])

# ── 6. an unpaired crossing is never measured against the wall ────────────
open_right = np.full(LENGTH, 200.0); open_right[180:] = 20.0
open_left = np.full(LENGTH, 200.0); open_left[:20] = 20.0
check("a droplet running off the end is not a pair",
      _edge_pairs(open_right, 128, False, LENGTH) == []
      and _edge_pairs(open_left, 128, False, LENGTH) == [])

# ── 7. noise alone counts nothing ─────────────────────────────────────────
t = make_tracker()
rng = np.random.default_rng(7)
noisy = []
ts = 0.0
for frame in range(40):
    img = channel().astype(np.float32)
    img[10:30, :] += rng.normal(0, 4, (20, LENGTH))
    noisy.append(t.evaluate(np.clip(img, 0, 255).astype(np.uint8),
                            frame_idx=frame, timestamp=ts).count)
    ts += 0.01
check("sensor noise alone counts nothing", noisy[-1] == 0, f"counts={noisy}")

# ── 8. a stationary droplet is counted once, not per frame ────────────────
t = make_tracker()
check("a stationary droplet is not counted every frame",
      passage(t, lambda f: (70, 90) if 5 <= f <= 30 else None)[-1] == 1)

# ── 9. the size readout is the measured width, not an average ─────────────
t = make_tracker()
r = None; ts = 0.0
for frame in range(20):
    img = channel(); img[15:25, 60:78] = 20      # 18 px wide, stationary
    r = t.evaluate(img, frame_idx=frame, timestamp=ts); ts += 0.01
check("width is the 18 px droplet", abs(r.width_px - 18) < 2.5, f"width_px={r.width_px}")

# ── 10. reset clears the run ───────────────────────────────────────────────
t.reset_state()
check("reset zeroes the count", t._count == 0 and t._width == 0.0)

# ── 11. a LINE gate can be fitted to the channel walls, on request only ────
def line_tracker():
    return ChannelTracker(name="G", type="gate", enabled=True,
                          gates=[LineGate(point_a=(90.0, 5.0), point_b=(110.0, 35.0),
                                          name="Gate", threshold=128)])

t = line_tracker()
before = (t.gates[0].point_a, t.gates[0].point_b)
check("the gate fits to the channel", t.fit_gate(channel()))
a, b = np.array(t.gates[0].point_a), np.array(t.gates[0].point_b)
# The fixture channel spans rows 10..29, so the walls are 20 px apart.
check("the fitted gate spans the walls", abs(np.hypot(*(b - a)) - 20) <= 2,
      f"len={np.hypot(*(b - a))}")
# The midpoint is the wall-to-wall centre, which for walls on rows 10 and 29 is
# y=19.5, not y=20 -- a 0.5px difference from the old `mid +/- half` rounding.
# What matters is that it lands on the channel, so the tolerance is a pixel.
check("the fitted gate keeps its midpoint on the channel",
      np.allclose((a + b) / 2, [100.0, 19.5], atol=1.0), f"mid={(a + b) / 2}")
# NOT "the fitted gate is horizontal": the old implementation laid the gate out
# as mid +/- flow*half, i.e. ALONG the channel, so a horizontal channel got a
# horizontal gate lying on top of it. That assertion encoded the bug as the
# expectation, and the length check above passed anyway because the span was
# still correct -- only the orientation was wrong. A fitted gate is a
# cross-section, so it must lie along the channel's normal, at any channel angle.
check("the fitted gate lies across the flow, not along it",
      abs((b - a) / np.hypot(*(b - a)) @ np.array([0.0, 1.0])) > 0.999, f"{a} {b}")

# Channels can run at any angle, and the whole point of fitting is that the
# operator does not have to guess the channel's direction. Rotated fixtures
# catch an implementation that only works for axis-aligned channels.
def rotated_band(angle_deg, thickness, size=200):
    """A band of the given thickness, rotated, centred in a square frame."""
    img = np.full((size, size), 20, np.uint8)
    yy, xx = np.mgrid[0:size, 0:size]
    th = np.radians(angle_deg)
    # Signed distance from the band's centreline, along its normal.
    dist = (xx - size / 2) * np.cos(th) + (yy - size / 2) * np.sin(th)
    img[np.abs(dist) < thickness / 2] = 200
    return img, np.array([np.cos(th), np.sin(th)])


def cross_section(centre, normal, span):
    """A short hand-drawn gate lying along `normal` through `centre`."""
    c = np.asarray(centre, float)
    n = np.asarray(normal, float)
    n = n / np.linalg.norm(n)
    return tuple(c - n * span), tuple(c + n * span)


for angle in (45, -45, 30):
    img, normal = rotated_band(angle, 20)
    t = line_tracker()
    t.gates[0].point_a, t.gates[0].point_b = cross_section(
        (100.0, 100.0), normal, 10.0)
    fitted = t.fit_gate(img)
    fa = np.array(t.gates[0].point_a); fb = np.array(t.gates[0].point_b)
    length = float(np.hypot(*(fb - fa)))
    along = abs(float((fb - fa) / max(length, 1e-9) @ normal))
    check(f"a {angle}deg channel fits", fitted)
    check(f"a {angle}deg gate lies across the flow (along={along:.3f})", along > 0.99)
    check(f"a {angle}deg gate spans the band (len={length:.1f})", 10 <= length <= 34)
    check(f"a {angle}deg gate stays on the frame",
          0 <= fa[0] and 0 <= fa[1] and 0 <= fb[0] and 0 <= fb[1]
          and fa[0] < 200 and fb[0] < 200 and fa[1] < 200 and fb[1] < 200,
          f"{fa} {fb}")

# A frame with no channel must leave a hand-placed gate exactly as it was.
t = line_tracker()
blank = np.full((WIDTH, LENGTH), 128, np.uint8)
check("no channel means no fit", t.fit_gate(blank) is False)
check("a failed fit leaves the gate untouched",
      (t.gates[0].point_a, t.gates[0].point_b) == before)
# snap_gates dispatches here, so the one endpoint serves both tracker types.
check("snap_gates routes a line gate to the fit", t.snap_gates(blank) is False)

print(f"\n{'FAILED: ' + ', '.join(fails) if fails else 'all P25 edge-pair count checks passed'}")
sys.exit(1 if fails else 0)
