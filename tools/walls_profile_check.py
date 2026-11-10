#!/usr/bin/env python3
"""The channel-wall fit holds on thick channels, a drawn centreline off the
channel, stubs, droplets and a lit background.

The defect this guards: on a clean white channel about 58 px wide the wall fit
was "not even close". The contour method binarises with a 21 px local window, so
it keeps only a thin ring at each edge of a wide channel; it missed outright
when the gates were drawn so the start->end centreline ran beside the channel,
and when a stub touched the channel it merged into one contour and returned a
rectangle 2.4x too tall (140 px for a 58 px channel).

Each case builds a synthetic frame with a KNOWN width, draws the gates the way
an operator does (long, and optionally low), and asserts the fitted width. No
server, no camera.

Run: python tools/walls_profile_check.py
"""
import itertools
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.trackers import ChannelTracker, LineGate, _wall_span_at  # noqa: E402

W, H = 1936, 484
fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        fails.append(name)


def make_frame(width, tilt_deg, kind, droplets, stub, sky, dark=False, seed=0):
    rng = np.random.default_rng(seed)
    f = np.zeros((H, W), np.float32)
    if kind == "grad":
        f += np.linspace(40, 140, W)[None, :]
    yc = H / 2 + 60
    ang = np.deg2rad(tilt_deg)
    yy, xx = np.mgrid[0:H, 0:W]
    d = yy - (yc + np.tan(ang) * (xx - W / 2))
    ch = np.abs(d) <= width / 2
    f[ch] = 235
    if kind == "soft":
        f = cv2.GaussianBlur(f, (0, 0), 2.0)
    if droplets:
        for x0 in range(500, 1500, 170):
            f[ch & (xx >= x0) & (xx < x0 + 60) & (np.abs(d) <= width * 0.35)] = 40
    if stub:
        f[(xx >= 330) & (xx < 390) & (yy > yc) & (yy < yc + width * 3)] = 235
    if sky:
        f[(d < -(width / 2 + 8)) & (yy < yc - width / 2 - 8)] = 235
    f += rng.normal(0, 4, f.shape)
    f = np.clip(f, 0, 255).astype(np.uint8)
    if dark:
        f = cv2.bitwise_not(f)
    return f, yc, ang


def fitted_width(frame, yc, ang, width, low, inverted=False, keep=None):
    """Width the tracker fits, with gates drawn 1.3x the channel, optionally low.
    `keep`, if a list, receives the tracker so a check can read its debug record."""
    gl = max(width * 1.3, 24)
    off = gl * 0.45 if low else 0.0

    def gate(x):
        top = yc + np.tan(ang) * (x - W / 2) - gl / 2 + off
        return (x, top), (x, top + gl)

    (a1, b1), (a2, b2) = gate(600), gate(1500)
    t = ChannelTracker(name="A", type="array", inverted=inverted,
                       start_gate=LineGate(point_a=a1, point_b=b1, name="S", inverted=inverted),
                       end_gate=LineGate(point_a=a2, point_b=b2, name="E", inverted=inverted))
    sm = np.array([(a1[0] + b1[0]) / 2, (a1[1] + b1[1]) / 2])
    em = np.array([(a2[0] + b2[0]) / 2, (a2[1] + b2[1]) / 2])
    walls = t._channel_walls(frame, sm, em)
    if keep is not None:
        keep.append(t)
    if walls is None:
        return None
    return _wall_span_at(walls, sm, walls["flow"])


def close(got, want):
    return got is not None and abs(got - want) <= max(4.0, 0.12 * want)


# 1. The reported case: a bright channel ~58 px wide beside a stub, gates low.
frame, yc, ang = make_frame(58, 0, "bin", False, True, False)
got = fitted_width(frame, yc, ang, 58, low=True)
check("58 px channel + stub, gates drawn low: fitted", close(got, 58), got)
got = fitted_width(frame, yc, ang, 58, low=False)
check("58 px channel + stub, gates on the channel: not inflated to 140 px", close(got, 58), got)

# 2. A sweep over width, tilt, background, droplets, stub, lit background, and
# where the gates sit.
bad, total = [], 0
for width, tilt, kind, drops, stub, sky, low in itertools.product(
        (16, 30, 58, 90), (0, 2), ("bin", "grad", "soft"), (0, 1), (0, 1), (0, 1), (0, 1)):
    frame, yc, ang = make_frame(width, tilt, kind, drops, stub, sky)
    got = fitted_width(frame, yc, ang, width, low)
    total += 1
    if not close(got, width):
        bad.append((width, tilt, kind, drops, stub, sky, low, got))
check(f"sweep: {total} geometries all fit within 12% (or 4 px)", not bad, bad[:5])

# 3. A dark channel on a bright background, with an inverted tracker.
bad = []
for width in (30, 58):
    frame, yc, ang = make_frame(width, 0, "bin", False, False, False, dark=True)
    got = fitted_width(frame, yc, ang, width, low=False, inverted=True)
    if not close(got, width):
        bad.append((width, got))
check("inverted tracker fits a dark channel", not bad, bad)

# 4. A frame with no channel is still a miss, never a made-up fit.
flat = np.full((H, W), 90, np.uint8)
check("a flat frame is a miss", fitted_width(flat, H / 2, 0.0, 30, low=False) is None)

# 5. The "Show wall detection" record says what was seen and why a method failed.
import json  # noqa: E402
from app.state import json_safe  # noqa: E402

kept = []
frame, yc, ang = make_frame(58, 0, "bin", False, True, False)
fitted_width(frame, yc, ang, 58, low=True, keep=kept)     # gates low: contour misses, profile fits
dbg = kept[0].wall_debug()
json.dumps(json_safe(dbg), allow_nan=False)                # the endpoint serialises it
check("debug: the pair in use is named and drawn", dbg["detected"] and dbg["chosen"] == "profile"
      and any(c["chosen"] and len(c["first"]) == 2 for c in dbg["candidates"]), dbg.get("chosen"))
check("debug: a miss says why", any(n.startswith("contour:") and "no bright pixels" in n
                                     for n in dbg["notes"]), dbg["notes"])
check("debug: the thresholded outlines are kept even on a miss",
      any(c["polys"] for c in dbg["contours"]), dbg["contours"])
check("debug: the profile strip and edge samples are kept",
      dbg["profiles"] and dbg["profiles"][0]["tops"] and len(dbg["profiles"][0]["strip"]) == 4)
kept = []
fitted_width(flat, H / 2, 0.0, 30, low=False, keep=kept)
dbg = kept[0].wall_debug()
check("debug: a frame with no channel explains itself", dbg["chosen"] is None and len(dbg["notes"]) >= 1,
      dbg["notes"])
check("debug: before any detection there is a hint, not an error",
      ChannelTracker(name="B", type="array").wall_debug()["detected"] is False)

print()
print("FAILED: " + ", ".join(fails) if fails else "all wall-fit checks passed")
sys.exit(1 if fails else 0)
