#!/usr/bin/env python3
"""P16 check: the array tracker's per-frame cost, and that the optimisation did
not change what it measures.

Two separate claims, asserted separately:

  SPEED    the engine's per-frame cost is under a budget
  FIDELITY the profile the array computes is the SAME profile the pre-optimisation
           code computed, on real frames from the test clip

Fidelity is the part that matters. A 4x speedup that quietly changed the
measurement would be a regression, not a fix -- and the detection threshold sits
at 0.5, so a small drift flips columns across the boundary. The reference
implementations are inlined below rather than imported, so the check keeps
working (and keeps failing) even if the old code is gone.

Measured before the fix, with the saved gates: 8.86 ms/frame (array on) vs
0.97 ms/frame (array off). After: 2.20 and 1.28.
"""
import json
import os
import re
import sys
import time

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
cv2.setNumThreads(1)          # single-threaded so the number is comparable

from app.trackers import TrackerEngine   # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLIP = os.path.join(ROOT, "recordings", "test.mkv")
TRACKERS = os.path.join(ROOT, "trackers.json")
# Generous vs the measured 2.20 ms, and far below the 8.86 ms it replaced. A
# budget in this band fails on the regression it was written for.
BUDGET_MS = 4.0
_failed: list[str] = []


def check(name, cond, info=""):
    if cond:
        print(f"ok: {name}")
    else:
        print(f"FAIL: {name} {info}")
        _failed.append(name)


def load_trackers():
    data = json.load(open(TRACKERS))
    return data if isinstance(data, list) else data["trackers"]


def read_frames(n=60):
    cap = cv2.VideoCapture(CLIP)
    frames = []
    while len(frames) < n:
        ok, f = cap.read()
        if not ok:
            break
        frames.append(f)
    cap.release()
    return frames


def dest_rect(width, length):
    return np.float32([[0, 0], [0, width - 1], [length - 1, width - 1], [length - 1, 0]])


def reference_liquid_profile(gray, corners, width, length, threshold):
    """The pre-P16 implementation, verbatim: full-frame float32 mask."""
    mask = np.where(gray > threshold, 1.0, 0.0).astype(np.float32)
    T = cv2.getPerspectiveTransform(corners, dest_rect(width, length))
    rect = cv2.warpPerspective(mask, T, (length, width), flags=cv2.INTER_NEAREST)
    return np.mean(rect, axis=0)


def reference_rectify(gray, corners, width, length):
    """The pre-P16 implementation, verbatim: full-frame INTER_LINEAR warp."""
    T = cv2.getPerspectiveTransform(corners, dest_rect(width, length))
    rect = cv2.warpPerspective(gray, T, (length, width), flags=cv2.INTER_LINEAR)
    return np.mean(rect, axis=0)


def bench(ts, frames, disable_array=False, n=40):
    eng = TrackerEngine()
    eng.load_dict(ts)
    for t in eng.trackers.values():
        if disable_array and t.type == "array":
            t.enabled = False
        t.reset_state()
        t._wall_cache = None
    for f in frames[:10]:
        eng.process(f)
    t0 = time.perf_counter()
    for f in frames[10:10 + n]:
        eng.process(f)
    return (time.perf_counter() - t0) / n * 1000.0


def main():
    ts = load_trackers()
    frames = read_frames(60)
    if len(frames) < 50:
        print(f"FAIL: only read {len(frames)} frames from {CLIP}")
        sys.exit(1)
    print(f"-- {len(frames)} frames at {frames[0].shape}")

    print("-- speed")
    both = bench(ts, frames)
    off = bench(ts, frames, disable_array=True)
    print(f"   both on {both:.2f} ms/frame, array off {off:.2f} ms/frame")
    check("engine is within the per-frame budget", both < BUDGET_MS, f"{both:.2f} ms")
    # The array is allowed to cost something; it is not allowed to cost 8 ms.
    check("array overhead is small", (both - off) < 2.0, f"{both - off:.2f} ms")

    print("-- fidelity: same profile as the pre-P16 implementation")
    eng = TrackerEngine()
    eng.load_dict(ts)
    arrays = [t for t in eng.trackers.values() if t.type == "array"]
    if not arrays:
        print("FAIL: no array tracker configured")
        sys.exit(1)
    t = arrays[0]
    worst_liquid = 0.0
    worst_rect = 0.0
    compared = 0
    for f in frames[:45]:
        gray = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
        geom = t._channel_corners(t._scene_frame(gray))
        if not geom:
            continue
        corners, width, length = geom
        got = t._liquid_profile(gray, geom)
        want = reference_liquid_profile(gray, corners, width, length, t.threshold)
        worst_liquid = max(worst_liquid, float(np.abs(got - want).max()))
        got_r = t._rectify(gray, geom)
        want_r = reference_rectify(gray, corners, width, length)
        worst_rect = max(worst_rect, float(np.abs(got_r - want_r).max()))
        compared += 1
    print(f"   {compared} frames: liquid max diff {worst_liquid:.3e}, rectify {worst_rect:.3e}")
    check("frames were actually compared", compared >= 10, str(compared))
    # Detection thresholds the liquid profile at 0.5, so the tolerance is tight
    # on purpose: a drift of even 0.01 would move columns across the boundary.
    check("liquid_profile is unchanged", worst_liquid < 1e-6, f"{worst_liquid:.3e}")
    check("rectify is unchanged", worst_rect < 1e-4, f"{worst_rect:.3e}")

    print("-- the optimisation is actually in place")
    # Read the CODE, not the whole file: these are source-shape assertions and
    # the obvious way to write them greps the source, which then matches the
    # comment explaining what changed and reports a false failure. Strip
    # comments and docstrings before looking, so the assertion is about the
    # executable text only.
    import ast
    import io
    import tokenize
    tree = ast.parse(open(os.path.join(ROOT, "app", "trackers.py")).read())
    code_only = []
    for tok in tokenize.generate_tokens(io.StringIO(ast.unparse(tree)).readline):
        if tok.type not in (tokenize.COMMENT, tokenize.STRING):
            code_only.append(tok.string)
    code = " ".join(code_only)
    flat_all = re.sub(r"\s+", "", code)

    # The regression this guards is a float32 full-frame mask, spelled
    # `np.where(gray > thr, 1.0, 0.0).astype(np.float32)`. Matched on the
    # whitespace-stripped text because the token join inserts spaces around
    # every dot and paren, so a pattern written the readable way never fires.
    check("no full-frame float32 mask remains",
          not re.search(r"np\.where\(.*?,1\.0,0\.0\)\.astype\(np\.float32\)", flat_all),
          "a np.where(...).astype(float32) full-frame mask is back")
    # The mask must be a uint8 CROP, not a uint8 of the whole frame. Assert the
    # shape rather than the exact source line: a previous version of this check
    # grepped one literal string and a negative control that renamed the
    # variable passed it, which is a check that cannot fail.
    body = ""
    if "def _liquid_profile" in code:
        body = code.split("def _liquid_profile")[1][:3000]
    # Strip spaces before matching: the token join renders `astype(np.uint8)`
    # as "astype ( np . uint8 )", so a pattern written the readable way never
    # matches correct code and reports a false failure.
    flat = re.sub(r"\s+", "", body)
    check("the mask is built from a crop",
          "astype(np.uint8)" in flat and "_channel_crop" in flat,
          body[:200])
    # ONE conversion in the engine's per-frame path. `evaluate` keeps its own
    # conversion because it is a public entry point the checks call directly
    # with BGR; that is deliberate, so the assertion targets process() alone.
    proc = code.split("def process")[1][:1200] if "def process" in code else ""
    check("the per-frame path converts once", proc.count("cvtColor") == 1,
          str(proc.count("cvtColor")))

    print(f"\n{'FAILED: ' + ', '.join(_failed) if _failed else 'all P16 performance checks passed'}")
    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()

