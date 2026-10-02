#!/usr/bin/env python3
"""P7B: wall detection is a one-time calibration, not a per-frame stage.

The defect this guards was never the cost of one detection -- it was 7.97 ms
measured once, with the cache force-invalidated 50 times. It was that detection
ran on EVERY frame, because `_channel_walls` cached only a HIT: on a view with
no channel the miss repeated ~100x/second forever. So the check asserts the
count, not the latency. A cheaper detector that still ran per frame would pass
a timing test and fail this one.

Three properties, and each has bitten:
  1. a HIT is detected once, not per frame
  2. a MISS is also detected once -- the actual fix
  3. Recalibrate re-arms detection, so a cached miss is not a dead end

Run: python tools/phase7b_wall_once_check.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8", errors="replace")


def code(text: str, js: bool = False) -> str:
    """Source with COMMENTS removed, spacing and code otherwise untouched.

    These files quote the old code in the prose explaining why it went, so a
    naive substring search matches the comment describing the removal. Tracks
    quote state so a `#` inside a string survives. `js=True` also strips `//`
    line comments, for static/app.js.
    """
    out = []
    for line in text.split("\n"):
        quote = None
        cut = None
        i = 0
        while i < len(line):
            ch = line[i]
            if quote:
                if ch == "\\":
                    i += 2
                    continue
                if line.startswith(quote, i):
                    i += len(quote)
                    quote = None
                    continue
            elif ch in "\"'":
                quote = '"""' if line.startswith(ch * 3, i) else ch
                i += len(quote)
                continue
            elif ch == "#" or (js and line.startswith("//", i)):
                cut = i
                break
            i += 1
        out.append(line if cut is None else line[:cut].rstrip())
    return "\n".join(out)


failures: list[str] = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok: {name}")
    else:
        failures.append(f"{name} {detail}")
        print(f"FAIL: {name} {detail}")


TRACKERS = read("app/trackers.py")
MAIN = read("app/main.py")
HTML = read("static/index.html")
APPJS = read("static/app.js")

detect = code(TRACKERS[TRACKERS.index("def _detect_walls("):
                      TRACKERS.index("def _walls_from_thresholded(")])

# ── 1. the duplicate FULL-FRAME thresholding is gone ─────────────────
# CORRECTED after the wall regression. This check originally asserted there was
# no blur and no threshold at all, on the plan's premise that "the filter chain
# already thresholds". That premise is false unless the operator has a threshold
# filter switched ON -- which they need not, and did not. With no threshold,
# cv2.findContours reads a GREY image, where every non-zero pixel is foreground,
# so the lit region inside the corridor merges into one blob: 451 contours
# instead of 29, and a 24 px gate came back as a 301 px channel.
#
# So the threshold is back, but only over the corridor strip. The property worth
# guarding is that it is LOCAL -- the old cost was thresholding 2.35 Mpixel to
# analyse an ~87 kpixel strip, and that waste is what 7B was really about.
detect = code(TRACKERS[TRACKERS.index("def _detect_walls("):
                      TRACKERS.index("def _threshold_corridor(")])
corr = code(TRACKERS[TRACKERS.index("def _threshold_corridor("):
                     TRACKERS.index("def _walls_from_thresholded(")])

check("_detect_walls itself does no thresholding",
      "cv2.GaussianBlur(" not in detect and "cv2.adaptiveThreshold(" not in detect,
      "the binarisation belongs in _threshold_corridor, not inline")
check("thresholding happens in the corridor helper, not full-frame",
      "cv2.adaptiveThreshold(" in corr)
check("the corridor is bounded by WALL_THICKNESS, not the whole frame",
      "WALL_THICKNESS" in corr and "gray[y0:y1, x0:x1]" in corr,
      "a full-frame threshold is exactly the cost 7B removed")
check("the outside of the corridor is left black",
      "np.zeros((h, w), np.uint8)" in corr)

check("a detection wider than the drawn gate is refused",
      "WALL_MAX_WIDTH_FACTOR" in code(TRACKERS)
      and "max_width" in corr or "max_width" in code(TRACKERS),
      "recalibrate re-adopts the corners, so an unbounded detection permanently "
      "inflates the ROI it measures against next time")

# ── 2. the per-frame step rows are gone ───────────────────────────────
check("wall_detect is recorded as ONE row", "wall_detect" in code(TRACKERS))
for gone in ("wall_blur", "wall_thresh", "wall_contour"):
    check(f"the {gone} timing row is gone", gone not in code(TRACKERS))
    check(f"the {gone} panel row is gone", gone not in code(MAIN))
check("the 7A profile tool is deleted",
      not (ROOT / "tools" / "phase7a_wall_profile.py").exists(),
      "it measured a path that now runs twice a session")

# ── 3. the stale raw-frame fetch is gone ──────────────────────────────
check("_scene_frame is deleted", "def _scene_frame" not in TRACKERS)
check("no tracker fetches the pre-filter stash",
      "get_raw_frame" not in code(TRACKERS),
      "the outline must be measured on the frame the operator is looking at")
check("the tracker no longer takes a separate scene argument",
      "scene=" not in code(TRACKERS))
_recal = MAIN[MAIN.index("async def recalibrate_tracker("):
              MAIN.index("async def recalibrate_tracker(") + 2000]
check("the recalibrate endpoint calibrates on the visible frame",
      "get_raw_frame" not in code(_recal))

# ── 4. a miss is cached and reported once ─────────────────────────────
walls = code(TRACKERS[TRACKERS.index("    def _channel_walls("):
                      TRACKERS.index("    def _report_wall_miss(")])
check("a MISS is cached, not just a hit",
      walls.count("self._wall_cache_key, self._wall_cache = key") == 2,
      "one assignment for a hit and one for a miss; caching only a hit is the "
      "defect this phase removes")
check("a miss is reported exactly once per geometry",
      "_wall_miss_reported" in code(TRACKERS))
check("the miss goes through log_event, not per-frame printing",
      "log_event" in code(TRACKERS))
_snap = TRACKERS[TRACKERS.index("def snap_gates("):TRACKERS.index("def fit_gate(")]
# Two invalidates remain and both are correct: the no-ROI early return, and the
# one BEFORE detection. What must not exist is a THIRD, on the failure path --
# that one re-armed the repetition this phase removes.
_fail_path = _snap[_snap.index("_channel_walls(gray"):]
check("snap_gates does NOT re-arm on the detection-failure path",
      "_invalidate_walls" not in _fail_path,
      "invalidating on the failure path re-arms the very repetition being removed")

# ── 5. the flinching panel line is gone, with no replacement ───────────
# Scanned through code(), because the surviving comment explains what was
# removed and quotes its id -- matching the raw file fails on the explanation.
APPJS_CODE = code(APPJS, js=True)
check("the hint element is gone from the HTML",
      "trk-thresh-hint" not in HTML)
check("no code writes to the removed hint",
      "trk-thresh-hint" not in APPJS_CODE,
      "a writer to a deleted element is dead code at best")
check("no replacement text was added in its place",
      "flat grey" not in APPJS_CODE and "flat grey" not in HTML,
      "the panel keeps only the fields the operator acts on")

# ── 6. the REAL tracker, driven ───────────────────────────────────────
# A source scan proves the shape of the code; this proves the behaviour. Uses
# a synthetic channel with dark side walls, which is what the detector needs.
import numpy as np  # noqa: E402

from app.trackers import (ChannelTracker, LineGate, _detect_walls,  # noqa: E402
                          WALL_MAX_WIDTH_FACTOR, WALL_THICKNESS)


def make_tracker():
    return ChannelTracker(
        name="P7B", type="array", threshold=128.0,
        start_gate=LineGate(name="Start", point_a=(304.0, 447.0),
                            point_b=(307.0, 521.0)),
        end_gate=LineGate(name="End", point_a=(632.0, 449.0),
                          point_b=(637.0, 533.0)))


def channel():
    """A channel with darker side walls and a textured interior.

    The walls are the point: `_channel_run` looks for a bright run along the
    centreline, so a uniform band with no dark edges reads differently from a
    real one. Noise gives the interior some structure without moving the walls.
    """
    img = np.zeros((720, 1280), np.uint8)
    img[:, 295:305] = 90
    img[:, 305:355] = 210
    img[:, 355:365] = 90
    rng = np.random.default_rng(0)
    return np.clip(img.astype(np.int16) + rng.normal(0, 12, img.shape),
                   0, 255).astype(np.uint8)


img = channel()
blank = np.zeros((720, 1280), np.uint8)

# Does the detector work at all on this frame? If it misses, the count-based
# assertions below would pass vacuously -- a tracker that never detects anything
# also never re-detects anything. So this is asserted FIRST and loudly.
mids = ((np.array([306.0, 484.0]), np.array([634.0, 491.0])))
t = make_tracker()
check("the detector still finds walls on a real channel",
      t.snap_gates(img) is True,
      "if this fails every count assertion below is meaningless")

# ── 7. a HIT is detected once across 200 steady frames ────────────────
STEADY = 200
t = make_tracker()
t.snap_gates(img)
after_snap = t._wall_detections
for _ in range(STEADY):
    t._channel_corners(img)
check(f"a wall hit is detected once across {STEADY} steady frames",
      t._wall_detections == after_snap,
      "%d -> %d detections" % (after_snap, t._wall_detections))

# ── 8. a MISS is detected once too -- the actual fix ───────────────────
t = make_tracker()
t.snap_gates(blank)
after_miss = t._wall_detections
for _ in range(STEADY):
    t._channel_corners(blank)
check(f"a wall MISS is detected once across {STEADY} steady frames",
      t._wall_detections == after_miss,
      "%d -> %d detections; a repeating miss is the defect being fixed"
      % (after_miss, t._wall_detections))

# ── 9. Recalibrate re-arms, so a cached miss is not a dead end ────────
check("Recalibrate re-arms detection after a cached miss",
      t.snap_gates(img) is True,
      "a tracker latched on its drawn gates with no way out is worse than one "
      "that retries and fails")

# ── 10. the tracker never detects during a normal update ──────────────
t = make_tracker()
t.snap_gates(img)
base = t._wall_detections
for i in range(50):
    t.evaluate(img, frame_idx=i)
check("a normal evaluate() never calls wall detection",
      t._wall_detections == base,
      "%d -> %d detections during steady evaluation" % (base, t._wall_detections))

# ── 11. the miss is reported once, not per frame ──────────────────────
import app.logging_bus as LB  # noqa: E402
_seen = []
_orig = LB.log_event
LB.log_event = lambda cat, msg, level="INFO", **kw: _seen.append(msg)
try:
    t2 = make_tracker()
    t2.snap_gates(blank)
    for _ in range(100):
        t2._channel_corners(blank)
    check("a permanent miss is reported exactly once",
          len(_seen) == 1, f"{len(_seen)} log lines for 100 frames")
    t2._invalidate_walls()
    t2.snap_gates(blank)
    check("Recalibrate lets the miss be reported again",
          len(_seen) == 2, f"{len(_seen)} lines after a recalibrate")
finally:
    LB.log_event = _orig

# ── 12. the cost, for the record ──────────────────────────────────────
# Measured on a REAL frame, never the synthetic one. With the blur and
# threshold gone, findContours reads the raw image, so any pixel noise becomes
# a contour: the synthetic frame below carries deliberate noise and yields ~49k
# contours against ~1 from a real frame, reporting ~63 ms for a call that
# actually costs ~1 ms. A cost figure quoted from the wrong image is worse than
# no figure at all.
import time  # noqa: E402
import cv2  # noqa: E402

CLIP = ROOT / "recordings" / "test.mkv"
real_ms = None
if CLIP.is_file():
    cap = cv2.VideoCapture(str(CLIP))
    ok, bgr = cap.read()
    cap.release()
    if ok:
        real = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        _detect_walls(real, np.array([306.0, 484.0]), np.array([634.0, 491.0]))
        t0 = time.perf_counter()
        for _ in range(20):
            _detect_walls(real, np.array([306.0, 484.0]), np.array([634.0, 491.0]))
        real_ms = (time.perf_counter() - t0) / 20 * 1000.0

if real_ms is not None:
    check("a detection on a real frame is cheaper than the old 8 ms path",
          real_ms < 8.0, f"{real_ms:.2f} ms")
    print(f"\n   one detection on a real frame: {real_ms:.2f} ms "
          f"(was ~7.97 thresholding the whole frame)")
    print("   and it runs twice a session, not once per frame")
else:
    print(f"\n   note: {CLIP.name} not found; skipping the per-call cost figure")

# ── 13. REGRESSION: recalibrate must not grow the drawing ─────────────
# The bug this check exists to prevent now. With no binarisation,
# findContours read the grey frame, the lit corridor merged into one blob, and
# a 24 px gate came back as a 301 px channel -- and because recalibrate
# RE-ADOPTS the detected corners as the gates, each press grew the ROI further.
# Asserted on the real clip, because a synthetic channel does not reproduce it:
# the failure needs surrounding lit background, not just a band.
if CLIP.is_file():
    cap2 = cv2.VideoCapture(str(CLIP))
    ok2, bgr2 = cap2.read()
    cap2.release()
    if ok2:
        real2 = cv2.cvtColor(bgr2, cv2.COLOR_BGR2GRAY)
        t7 = ChannelTracker(
            name="P7Breal", type="array", threshold=128.0,
            start_gate=LineGate(name="Start", point_a=(345.5, 462.5),
                                point_b=(345.5, 486.5)),
            end_gate=LineGate(name="End", point_a=(632.0, 463.5),
                              point_b=(632.0, 487.5)))
        drawn = float(np.hypot(0.0, 486.5 - 462.5))
        snapped = t7.snap_gates(real2)
        if snapped:
            # Measure the GATE, not `_quad`: `_quad` is only filled by
            # evaluate(), whereas snap_gates has ALREADY re-adopted the detected
            # corners into the gates -- and the gates are the red line the
            # operator is actually looking at.
            ga = np.array(t7.start_gate.point_a, float)
            gb = np.array(t7.start_gate.point_b, float)
            got_w = float(np.hypot(gb[0] - ga[0], gb[1] - ga[1]))
            check("recalibrate does not inflate the channel beyond the drawing",
                  got_w <= drawn * WALL_MAX_WIDTH_FACTOR,
                  f"drew a {drawn:.0f} px gate, detection returned {got_w:.0f} px")
            check("the detected channel is a plausible size, not the corridor",
                  got_w < WALL_THICKNESS,
                  f"{got_w:.0f} px is at or beyond the {WALL_THICKNESS} px "
                  f"corridor -- that means detection found the search band")
        else:
            check("recalibrate finds the channel on a real frame", False,
                  "the two checks above need a hit to measure")

print(f"\n{'FAILURES: ' + ', '.join(failures) if failures else 'phase 7B wall-once checks passed'}")
sys.exit(1 if failures else 0)