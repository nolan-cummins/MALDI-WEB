#!/usr/bin/env python3
"""frames.csv lists exactly the frames that are in the video.

Regression: write_frame() recorded a frame's source index BEFORE offering it to
the spool, so a refused frame (ring full / disk cap) was in the sidecar but not
in the file. A session that refused 10,090 of 36,996 frames wrote a 36,996-row
raw.frames.csv for a 26,906-frame raw.mkv, so video_frame k no longer meant row
k. No ffmpeg, no server.
"""
import collections
import csv
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.video import RamSpool, VideoSaver  # noqa: E402

fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        fails.append(name)


frame = np.zeros((8, 8), np.uint8)
with tempfile.TemporaryDirectory() as tmp:
    saver = VideoSaver("raw")
    saver._source_frames = collections.deque(maxlen=200000)     # what start() sets up
    saver.spool = RamSpool(tmp, frame.nbytes, max_frames=5)     # nothing drains it
    results = [saver.write_frame(frame, source_frame=100 + k) for k in range(8)]
    check("the first 5 are accepted, the last 3 refused", results == [True] * 5 + [False] * 3, results)
    check("refusals are counted", saver.dropped == 3, saver.dropped)
    check("the sidecar holds only accepted frames", saver.source_frames == [100, 101, 102, 103, 104],
          saver.source_frames)
    saver.write_sidecars(Path(tmp))
    rows = list(csv.DictReader(open(Path(tmp) / "raw.frames.csv")))
    check("one sidecar row per frame in the video", len(rows) == 5, len(rows))
    check("video_frame k is row k", [int(r["video_frame"]) for r in rows] == list(range(5)))
    check("the refused source frames are absent (the gap is visible in data.csv)",
          [int(r["source_frame"]) for r in rows] == [100, 101, 102, 103, 104])

print("\nall checks passed" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
