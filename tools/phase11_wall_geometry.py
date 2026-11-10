#!/usr/bin/env python3
"""P11 deterministic wall-geometry property test (offline, no browser).

The live telemetry check samples a handful of frames from a running video, which
turned out to be too weak: with the wall-bracketing rule disabled, 21 of 30
frames fail to detect a channel at all — but a short live sample can easily
land entirely on the frames that still work, and the check passes. (Verified:
that negative control passed 24/24 before this file existed.)

So assert the property over a fixed, deterministic set of frames instead:

  * the channel is detected on EVERY frame (no silent fallback to the drawn
    gates, which is what produced a 57px-wide "channel" that was really just
    the gate length);
  * the start and end of the recovered quad are the same width, i.e. it is a
    rectangle rather than the deformed trapezoid.

Run with the VENV python (needs cv2):
    ~/.venvs/maldi-web/bin/python tools/phase11_wall_geometry.py
"""
import math
import os
import sys

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.trackers import (ChannelTracker, LineGate, _detect_walls,   # noqa: E402
                          _line_intersect)

# The gates as they were originally drawn by hand: 57px and 54px long, the
# first 2 degrees off vertical. This is the state the bug was reported in.
START_A, START_B = np.array([345, 449], float), np.array([343, 506], float)
END_A, END_B = np.array([636, 453], float), np.array([636, 507], float)
FRAMES = list(range(0, 600, 20))
CLIP = "recordings/test.mkv"


def start_gate_at(tr, quad, i, j):
    return (math.hypot(tr.start_gate.point_a[0] - quad[i][0], tr.start_gate.point_a[1] - quad[i][1]) <= 1.0
            and math.hypot(tr.start_gate.point_b[0] - quad[j][0], tr.start_gate.point_b[1] - quad[j][1]) <= 1.0)


def end_gate_at(tr, quad, i, j):
    return (math.hypot(tr.end_gate.point_a[0] - quad[i][0], tr.end_gate.point_a[1] - quad[i][1]) <= 1.0
            and math.hypot(tr.end_gate.point_b[0] - quad[j][0], tr.end_gate.point_b[1] - quad[j][1]) <= 1.0)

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


def main():
    if not os.path.exists(CLIP):
        print(f"SKIP: {CLIP} not found")
        return 0
    cap = cv2.VideoCapture(CLIP)
    start_mid, end_mid = (START_A + START_B) / 2, (END_A + END_B) / 2
    widths, deltas, missed, drawn_fallback = [], [], [], 0
    gates_off_quad, box_heights, box_lengths = [], [], []
    # A real tracker on the hand-drawn gates, so the gate-adoption and droplet
    # paths are exercised exactly as the server runs them.
    # P25: the default is 85 because the detection signal is now MEAN GREY
    # (0..255), the same trace the plot draws. It used to default to 60, which
    # was tuned for the 0..1 liquid-fraction profile this detector replaced --
    # 85 sits in the gap between the channel's own brightness and a droplet's,
    # and matches the threshold the operator would set by eye on the plot.
    tr = ChannelTracker(
        name="test", type="array", threshold=float(os.environ.get("P11_THRESH", 85)),
        inverted=os.environ.get("P11_INV", "1") == "1",
        start_gate=LineGate(name="Start", point_a=tuple(START_A), point_b=tuple(START_B)),
        end_gate=LineGate(name="End", point_a=tuple(END_A), point_b=tuple(END_B)))
    for frame_no in FRAMES:
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_no)
        ok, frame = cap.read()
        if not ok:
            continue
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        found = _detect_walls(gray, start_mid, end_mid)
        if found is None:
            missed.append(frame_no)
            continue
        (p1, d1), (p2, d2), flow = found
        perp = (-flow[1], flow[0])
        corners = [_line_intersect(p1, d1, start_mid, perp), _line_intersect(p2, d2, start_mid, perp),
                   _line_intersect(p2, d2, end_mid, perp), _line_intersect(p1, d1, end_mid, perp)]
        if any(c is None for c in corners):
            missed.append(frame_no)
            continue
        w_start = math.hypot(corners[0][0] - corners[1][0], corners[0][1] - corners[1][1])
        w_end = math.hypot(corners[3][0] - corners[2][0], corners[3][1] - corners[2][1])
        widths.append((w_start, w_end))
        deltas.append(abs(w_start - w_end))
        if w_start > 60:
            drawn_fallback += 1
        # The gates must BE the quad edges, and a droplet box must span the full
        # channel height — both were reported as visual bugs.
        # Fit is explicit now (nothing snaps the gates on its own); press it on
        # each sampled frame, as the operator would, then evaluate.
        tr.snap_gates(gray)
        tr.evaluate(frame, frame_idx=frame_no)
        q = tr._quad
        if not q or not (start_gate_at(tr, q, 0, 1) and end_gate_at(tr, q, 3, 2)):
            gates_off_quad.append(frame_no)
        box = tr._contours[0]["points"] if tr._contours else None
        if box:
            a = box
            # The box is [start,top], [start,bottom], [stop,bottom], [stop,top],
            # so the HEIGHT is a[0]->a[1]. a[0]->a[3] is its length along the
            # channel, which is the droplet's size, not the box's depth.
            box_heights.append((math.hypot(a[0][0] - a[1][0], a[0][1] - a[1][1]), w_start))
            box_lengths.append(tr._contours[0].get("frac"))
        else:
            box_heights.append((None, w_start))
            box_lengths.append(None)
    cap.release()

    tested = len(widths) + len(missed)
    print(f"frames tested {tested}, detected {len(widths)}, missed {len(missed)}")
    check("channel detected on every sampled frame", not missed,
          f"missed {len(missed)}/{tested}: {missed[:8]}")
    check("after Fit the gates are the channel edges",
          not gates_off_quad, f"off-quad on frames {gates_off_quad[:8]}")
    if widths:
        ws = [w[0] for w in widths]
        check("recovered width is stable across frames", max(ws) - min(ws) <= 14.0,
              f"{min(ws):.0f}-{max(ws):.0f}px")
        check("the quad is a rectangle on every frame", max(deltas) <= 2.0,
              f"max gate-to-gate delta {max(deltas):.1f}px (the old picker gave 24px)")
        check("no frame fell back to the drawn gate length", drawn_fallback == 0,
              f"{drawn_fallback} frames wider than 60px")
    drawn = [b for b, _ in box_heights if b is not None]
    # "Always on" is a box covering (almost) the whole channel: the threshold
    # sits on the wrong side of the channel's own brightness, so the "droplet"
    # is the entire channel. Such a span is not a detection and must not draw.
    # The server reports the span as a fraction of the channel, in the same
    # space as its own guard — measuring the projected points instead would
    # compare a foreshortened length against a rectified one.
    giant = [(i, f) for i, f in enumerate(box_lengths) if f is not None and f > 0.95]
    check("no droplet box spans the whole channel (the 'always on' box)",
          not giant, f"spans >95% of the channel on frames "
                     f"{[FRAMES[i] for i, _ in giant][:8]}")
    check("a droplet box is drawn on at least one frame (a droplet really passes)",
          drawn, f"boxes on {len(drawn)}/{len(box_heights)} frames")
    if drawn:
        ratios = [b / ch for b, ch in box_heights if b is not None]
        check("the droplet box spans the FULL channel height", min(ratios) >= 0.85,
              f"box/channel height ratio {min(ratios):.2f}-{max(ratios):.2f} "
              f"(the old 12-row inset gave ~0.35)")
    print(f"\n{_checks - len(_failed)}/{_checks} passed")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
