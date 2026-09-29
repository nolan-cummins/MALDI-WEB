#!/usr/bin/env python3
"""P4.1: tracker telemetry must be delta-encoded, not a full window per tick.

Why this exists
---------------
The 30 Hz telemetry originally re-sent the entire retained history (up to 500
samples) to every connected browser, on the event loop. `json.dumps` holds the
GIL, so that CPU was stolen from the video producer thread -- which is why both
the stream *and* the tracker plot looked sluggish at once, and why FPS fell as
browser sessions accumulated.

`ChannelTracker.telemetry(cursor)` therefore sends only the samples produced
since the client's last frame, with a full seed on connect and after a reset.

Run:  python tools/phase4_telemetry_check.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.trackers import ChannelTracker, LineGate, TrackerAction  # noqa: E402

BLACK = np.zeros((10, 10), np.uint8)
WHITE = np.full((10, 10), 200, np.uint8)

_checks = 0


def check(name, cond, info=""):
    global _checks
    _checks += 1
    if not cond:
        print(f"FAIL: {name} {info}")
        sys.exit(1)
    print(f"ok: {name}")


def build_tracker():
    tracker = ChannelTracker(
        "C1",
        gates=[LineGate((1, 1), (1, 8), threshold=100)],
        actions=[TrackerAction(command="x", edge="rising")],
    )
    tracker.evaluate(BLACK, timestamp=0.0)
    return tracker


def main():
    t = build_tracker()

    seed = t.telemetry(None)
    check("first frame is a full seed", seed["seed"] is True, str(seed.get("seed")))
    check("seed carries the whole window", len(seed["h"]) == 1, str(len(seed["h"])))
    cursor = seed["total"]

    t.evaluate(WHITE, timestamp=0.01)
    d1 = t.telemetry(cursor)
    check("next frame is a delta", d1["seed"] is False, str(d1.get("seed")))
    check("delta holds only new samples", len(d1["h"]) == 1, str(len(d1["h"])))
    check("total advances by the delta", d1["total"] == cursor + 1, str(d1["total"]))
    cursor = d1["total"]

    for i in range(5):
        t.evaluate(BLACK, timestamp=0.02 + i * 0.01)
    d5 = t.telemetry(cursor)
    check("multi-frame gap arrives whole", len(d5["h"]) == 5 and d5["seed"] is False, str(len(d5["h"])))
    cursor = d5["total"]

    d0 = t.telemetry(cursor)
    check("idle tick is empty", d0["h"] == [] and d0["total"] == cursor, str(d0["h"]))

    ahead = t.telemetry(cursor + 500)
    check("cursor ahead of server re-seeds", ahead["seed"] is True, str(ahead.get("seed")))

    t.reset_state()
    check("reset rewinds the sample counter", t._sample_total == 0, str(t._sample_total))
    check("reset makes clients re-seed", t.telemetry(cursor)["seed"] is True)

    for i in range(300):
        t.evaluate(BLACK, timestamp=1.0 + i * 0.01)
    full = t.telemetry(None)
    cur = full["total"]
    small = t.telemetry(cur)
    full_bytes = len(json.dumps(full["h"]))
    small_bytes = len(json.dumps(small["h"]))
    print(f"     full window {full_bytes}B vs idle delta {small_bytes}B")
    check("delta is cheaper than the full window", small_bytes < full_bytes, f"{small_bytes} !< {full_bytes}")

    print(f"phase4-telemetry-check-ok ({_checks} checks)")


if __name__ == "__main__":
    main()
