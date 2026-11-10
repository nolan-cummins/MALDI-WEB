"""data.csv states when a frame was GRABBED, not when its row was written.

The capture thread stamps perf_counter_ns at the grab; the stamp rides the
recorder feed and DataLogger writes it. Before, the row was stamped when the
recorder thread dequeued the frame, so it ran late by the frame's time in the
feed. Offline: no camera, no server.

    python tools/frame_time_check.py
"""
import csv
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np                                              # noqa: E402
from app.datalogger import DataLogger                           # noqa: E402
from app.filters import FilterPipeline                          # noqa: E402
from app.state import (Q_rec_raw, rec_feed_put, rec_feed_reset,  # noqa: E402
                       state, state_lock)
from app.trackers import TrackerEngine                          # noqa: E402

LATE_S = 0.5   # how long the frame "sat in the feed"

# 1. The stamp rides the feed with its frame.
rec_feed_reset()
t_grab = time.perf_counter_ns()
assert rec_feed_put("raw", np.zeros((4, 4), np.uint8), 7, t_grab)
frame, n, size, got = Q_rec_raw.get_nowait()
assert (n, got) == (7, t_grab), (n, got)
rec_feed_reset()

# 2. DataLogger writes the grab time, in both time columns.
with tempfile.TemporaryDirectory() as td:
    lg = DataLogger(str(Path(td) / "data.csv"), None, FilterPipeline(),
                    TrackerEngine(), state, state_lock)
    grab_wall = time.time()
    grab_perf = time.perf_counter_ns()
    time.sleep(LATE_S)                       # the backlog
    lg.on_frame(source_frame=1, perf_ns=grab_perf)
    lg.on_frame(source_frame=2)              # no stamp: falls back to "now"
    lg.close()
    for name in ("data_frames.csv", "data.csv"):
        rows = list(csv.DictReader(open(Path(td) / name, newline="")))
        assert len(rows) == 2, (name, len(rows))
        assert int(rows[0]["perf_counter_ns"]) == grab_perf, name
        off = float(rows[0]["timestamp"]) - grab_wall
        assert abs(off) < 0.05, f"{name}: wall time is {off:+.3f} s from the grab"
        late = (int(rows[1]["perf_counter_ns"]) - grab_perf) / 1e9
        assert late >= LATE_S, f"{name}: unstamped row should read now ({late:.3f} s)"

print("frame_time_check: ok")
