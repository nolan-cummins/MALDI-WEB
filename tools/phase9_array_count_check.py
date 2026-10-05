# --PART1--
#!/usr/bin/env python3
"""Array tracker: wall-based geometry + one count per droplet.

Synthetic, not browser: the failure these lock down is a counting bug in
_tracked-interval bookkeeping, which a DOM assertion cannot see.
"""
import sys
import numpy as np

from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.trackers import ChannelTracker, LineGate

LENGTH, WIDTH = 200, 40
fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f" {info}"))
    if not cond:
        fails.append(name)


def channel():
    """Channel running left->right: bright interior, dark walls above and below.

    The gates are vertical crossings, so they must actually cross the two walls;
    an axis-aligned bright bar instead of a horizontal channel would leave the
    wall detection with nothing to find.
    """
    img = np.full((WIDTH, LENGTH), 20, np.uint8)
    img[10:30, :] = 200
    return img


def make_tracker():
    return ChannelTracker(
        name="A", type="array", enabled=True,
        start_gate=LineGate(point_a=(20.0, 10.0), point_b=(20.0, 29.0),
                            name="Start", threshold=128, inverted=False),
        end_gate=LineGate(point_a=(180.0, 10.0), point_b=(180.0, 29.0),
                          name="End", threshold=128, inverted=False),
        threshold=128, inverted=False,
    )


# ── 1. a droplet crossing the channel counts exactly once ──────────────────
t = make_tracker()
ts = 0.0
counts = []
for frame in range(26):
    img = channel()
    # Droplet travels right, present frames 6..15, with one-frame gaps to stress
    # matching. It must stay wider than one frame of travel or overlap matching
    # correctly reports a departure, which is a property of the fixture, not the
    # tracker: 14 px wide moving 5 px/frame keeps a healthy overlap.
    if 6 <= frame <= 15 and frame % 3 != 1:
        x = 40 + (frame - 6) * 5
        img[15:25, x:x + 14] = 20
    r = t.evaluate(img, frame_idx=frame, timestamp=ts)
    ts += 0.01
    counts.append(r.count)
check("droplet counted at least once", counts[-1] >= 1, f"counts={counts}")
check("droplet counted exactly once", counts[-1] == 1, f"counts={counts}")
check("count is monotonic", all(b >= a for a, b in zip(counts, counts[1:])), f"counts={counts}")

# ── 2. P25: a stationary droplet is recognised, not re-counted ────────────
# The old version asserted frames_seen, an age counter that existed so an
# interval could be believed only after surviving a frame or two. The edge-pair
# detector has no such thing: a pair is complete the moment both its edges are
# in the channel, and is held in _prev_pairs only so it is not counted twice.
t2 = make_tracker()
seen = []
for frame in range(10):
    img = channel()
    img[15:25, 60:74] = 20          # stationary droplet, present every frame
    t2.evaluate(img, frame_idx=frame, timestamp=frame * 0.01)
    seen.append(len(t2._prev_pairs))
check("the stationary droplet stays tracked", seen[-1] == 1, f"tracked={seen}")
check("it is never counted again", t2._count == 1, f"count={t2._count}")

# ── 3a. a quiet channel with only sensor noise counts nothing ────────────────
t3 = make_tracker()
rng = np.random.default_rng(7)
for frame in range(30):
    img = channel().astype(np.int16)
    img += rng.integers(-25, 26, img.shape, dtype=np.int16)   # real sensor amplitude
    t3.evaluate(np.clip(img, 0, 255).astype(np.uint8), frame_idx=frame, timestamp=frame * 0.01)
check("sensor noise alone counts nothing", t3._count == 0, f"count={t3._count}")

# ── 3b. one droplet whose contrast dips below threshold counts once ──
t3b = make_tracker()
for frame in range(30):
    img = channel()
    if 8 <= frame <= 20:
        # grey droplet: visible on odd frames, momentarily lost on even ones
        value = 20 if frame % 2 else 150
        x = 40 + (frame - 8) * 5
        img[15:25, x:x + 14] = value
    t3b.evaluate(img, frame_idx=frame, timestamp=frame * 0.01)
check("flickering-contrast droplet counted once", t3b._count == 1, f"count={t3b._count}")

# ── 4. the drawn gates define the channel; Fit snaps them to the walls ─────
t4 = make_tracker()
img = channel()
t4.evaluate(img, frame_idx=0, timestamp=0.0)
check("nothing is detected on a normal frame", t4._wall_cache is None and t4._wall_detections == 0,
      f"cache={t4._wall_cache} detections={t4._wall_detections}")
check("quad is the drawn gates, corner for corner",
      t4._quad is not None and len(t4._quad) == 4
      and sorted(map(tuple, t4._quad)) == sorted([(20.0, 10.0), (20.0, 29.0), (180.0, 10.0), (180.0, 29.0)]),
      f"quad={t4._quad}")
check("Fit finds the walls on request", t4.snap_gates(img) is True and t4._wall_cache is not None,
      f"cache={t4._wall_cache}")

# ── 5. gates drawn wider than the channel are NOT silently refitted ─────────
# A hand-drawn line that overshoots the walls reads background as channel;
# that is the operator's drawing, and fixing it is what Fit is for.
wide = ChannelTracker(
    name="W", type="array", enabled=True,
    start_gate=LineGate(point_a=(20.0, 2.0), point_b=(20.0, 37.0), name="Start"),
    end_gate=LineGate(point_a=(180.0, 2.0), point_b=(180.0, 37.0), name="End"),
    threshold=128)
wide.evaluate(img, frame_idx=0, timestamp=0.0)
check("overshooting gates stay as drawn (no auto fit)",
      wide._wall_detections == 0 and wide.start_gate.point_a == (20.0, 2.0), wide.start_gate.point_a)
check("Fit tightens them to the walls", wide.snap_gates(img) is True
      and abs(wide.start_gate.point_b[1] - wide.start_gate.point_a[1]) < 24,
      (wide.start_gate.point_a, wide.start_gate.point_b))

print("FAILURES:" if fails else "all array-count checks passed", *fails)
sys.exit(1 if fails else 0)
