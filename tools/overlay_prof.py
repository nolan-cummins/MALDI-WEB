"""Where _compose_processed_bgr spends its time.

Phase 2 rewrote this function to draw everything the canvas draws, and the live
recorder immediately reported the processed spool at several ms per frame -- 3.7
cores at 434 fps, and a reason the filter thread could not keep up. The overlay
is drawn per frame on the recording thread, so every millisecond here comes
straight out of the processed view's budget.

This times each stage in isolation on real geometry, so the expensive one is
named rather than guessed at.

The container is contended: repeated runs on identical input have varied about
6x here (1.7-10.5 ms for the 12-contour case). Read the band, not a single
number. The "OLD full-frame fill" row is printed as a reference baseline for the
bbox-local `_fill` that replaced it -- it is not what the code costs today.

Run:  .venv\\Scripts\\python.exe tools\\overlay_prof.py
"""
import sys
import time
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import main as M                       # noqa: E402
from app import overlay as OV                    # noqa: E402
from app.trackers import ChannelTracker, LineGate  # noqa: E402

W, H = 1936, 442
BUDGET_MS = 1000.0 / 434.0


def ms(fn, n=60):
    fn()
    t0 = time.perf_counter()
    for _ in range(n):
        fn()
    return (time.perf_counter() - t0) / n * 1000.0


def main():
    rng = np.random.default_rng(3)
    gray = rng.integers(0, 255, (H, W), dtype=np.uint8)

    print(f"geometry {W}x{H}, budget at 434 fps = {BUDGET_MS:.2f} ms\n")

    print("baseline (unavoidable, the payload itself):")
    print(f"  GRAY2BGR inflate         {ms(lambda: cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)):6.3f} ms")

    # No trackers at all.
    M._histogram_roi = None
    M._tracker_engine.clear_all()
    print("\ncompose with nothing drawn:")
    print(f"  _compose_processed_bgr   {ms(lambda: M._compose_processed_bgr(gray)):6.3f} ms")

    # ROI only -- this is the dashed rectangle Phase 2 introduced.
    M._histogram_roi = (362, 96, 893, 325)
    print("\ncompose with the ROI (a dashed rectangle):")
    print(f"  _compose_processed_bgr   {ms(lambda: M._compose_processed_bgr(gray)):6.3f} ms")
    rect = [(362, 96), (893, 96), (893, 325), (362, 325)]
    print(f"  dashed ROI stroke alone  "
          f"{ms(lambda: OV._stroke(np.zeros((H, W, 3), np.uint8), rect, (0, 255, 255), 1, 1.0, closed=True, dash=(6, 4), aa=False)):6.3f} ms")

    # One array tracker, which is what a real session has.
    t = ChannelTracker(
        name="Array1", type="array",
        start_gate=LineGate(name="Start", point_a=(512, 104), point_b=(510, 325)),
        end_gate=LineGate(name="End", point_a=(777, 110), point_b=(775, 325)))
    t._quad = [[511.5, 201.0], [776.5, 196.5], [780.0, 300.0], [508.0, 300.0]]
    M._tracker_engine.add_tracker(t)
    print("\ncompose with one array tracker (no contours):")
    print(f"  _compose_processed_bgr   {ms(lambda: M._compose_processed_bgr(gray)):6.3f} ms")

    # Now with contours, which is the fill-and-blend path.
    t._contours = [{"points": [[520 + i * 6, 120 + (i % 5) * 30],
                               [530 + i * 6, 120 + (i % 5) * 30],
                               [525 + i * 6, 140 + (i % 5) * 30]]}
                   for i in range(12)]
    print("\ncompose with 12 droplet contours (the real session):")
    total = ms(lambda: M._compose_processed_bgr(gray))
    print(f"  _compose_processed_bgr   {total:6.3f} ms   "
          f"({'OVER' if total > BUDGET_MS else 'within'} the {BUDGET_MS:.2f} ms budget)")

    # Isolate the fill: it allocates and blends whole-frame arrays.
    img = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    polys = [np.array([[[i * 20, 10], [i * 20 + 15, 10], [i * 20 + 8, 30]]],
                      dtype=np.int32) for i in range(12)]

    def fill_path():
        mask = np.zeros(img.shape[:2], np.uint8)
        cv2.fillPoly(mask, polys, 255)
        blended = cv2.addWeighted(img, 0.84,
                                  np.full_like(img, (92, 214, 255)), 0.16, 0.0)
        np.copyto(img, blended, where=mask[:, :, None].astype(bool))

    print(f"\n  the OLD full-frame fill   {ms(fill_path):6.3f} ms  "
          f"(reference only -- the bbox-local _fill replaces this)")
    print(f"  np.full_like alone       {ms(lambda: np.full_like(img, (92, 214, 255))):6.3f} ms")
    print(f"  addWeighted alone        {ms(lambda: cv2.addWeighted(img, 0.84, img, 0.16, 0.0)):6.3f} ms")

    M._tracker_engine.clear_all()
    M._histogram_roi = None
    return 0


if __name__ == "__main__":
    sys.exit(main())
