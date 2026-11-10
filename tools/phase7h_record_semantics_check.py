#!/usr/bin/env python
"""P7H: recording keeps EVERY frame, and lives on its own thread.

Runs without a camera. The two rules that matter and that used to be violated:

  1. The operator's fps is the CONTAINER's playback rate, not a recording rate.
     A 100 Hz source recorded "at 30 fps" used to keep every 3rd frame and call
     the rest `skipped`. That is frame loss and it is now impossible.
  2. Recording must not execute on the filter thread, and raw must not be
     recovered from the single-slot stash that only happened to be correct
     because it was written by the same thread that read it.
"""
import inspect
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.state import (Q_raw, rec_feed_put, rec_feed_stats,   # noqa: E402
                       rec_feed_reset, next_source_frame_n, state, state_lock)
from app.video import VideoSaver                               # noqa: E402
from app import main as M                                      # noqa: E402
from app.datalogger import DataLogger                          # noqa: E402

_fails = []


def check(label, ok, info=""):
    print(f"{'ok  ' if ok else 'FAIL'}  {label}" + (f"  [{info}]" if info else ""))
    if not ok:
        _fails.append(label)


# ── 1. the rate governor is gone ─────────────────────────────────────
src = inspect.getsource(VideoSaver.set_fps)
check("set_fps no longer computes a stride", "_stride = int(round(" not in src)
check("_should_keep no longer exists", not hasattr(VideoSaver, "_should_keep"))

s = VideoSaver("raw")
s.set_fps(30, source_fps=100.0)      # 100 Hz source, "30 fps" requested
st = s.stats()
check("a 3.3x downsample no longer drops frames", s.skipped == 0,
      f"skipped={s.skipped} (used to be ~66 of every 100)")
check("the manifest no longer reports a source_stride", "source_stride" not in st,
      str(sorted(st)))
check("the manifest reports the playback rate instead", st.get("playback_fps") == 30.0,
      str(st.get("playback_fps")))

# ── 2. the feeds are bounded by BYTES and never silently discard ────
from app.state import (REC_FEED_MAX_BYTES, REC_FEED_MAX_FRAMES,  # noqa: E402
                       rec_feed_release)
rec_feed_reset()
check("the feed bound is expressed in BYTES, not frames",
      REC_FEED_MAX_BYTES > 0 and isinstance(REC_FEED_MAX_BYTES, int),
      f"{REC_FEED_MAX_BYTES / 1024 / 1024:.0f} MB per feed "
      f"(count backstop {REC_FEED_MAX_FRAMES})")

# Fill the raw feed with real 4.7 MB 12-bit-sized frames until it refuses.
BIG = np.zeros((1216, 1936), np.uint16)          # 4.7 MB, the largest we support
mb, refused = 0.0, 0
# P7J: this was a hardcoded `range(400)`, which happened to overshoot the old
# 1.5 GB budget by 400 * 4.7 MB. Raising the ceiling to 4 GB made 400 frames
# stop being enough to reach it, and the check silently stopped testing
# anything. The count is now DERIVED from the budget so the check keeps
# meaning whatever the ceiling is set to.
_n = int(REC_FEED_MAX_BYTES / BIG.nbytes) + 20
for i in range(_n):
    if not rec_feed_put("raw", BIG, i):
        refused += 1
        break
    mb += BIG.nbytes / 1024 / 1024
fs = rec_feed_stats()
check("a 12-bit-sized feed refuses once the BYTE budget is reached",
      refused > 0, f"{mb:.0f} MB queued, budget {REC_FEED_MAX_BYTES / 1048576:.0f} MB")
check("the refusal is counted, not silently dropped",
      fs["raw_full"] == refused, f"full={fs['raw_full']} refused={refused}")
check("the reported backlog matches the byte budget",
      abs(fs["raw_backlog_mb"] - mb) < 1.0,
      f"reported {fs['raw_backlog_mb']} MB, queued {mb:.1f} MB")
check("a byte budget, not a frame count: a tiny frame still fits in the headroom",
      rec_feed_put("raw", np.zeros((4, 4), np.uint8), 10 ** 6) is True,
      f"a 16-byte frame was refused with {fs['raw_backlog_mb']} of "
      f"{REC_FEED_MAX_BYTES / 1048576:.0f} MB in use -- that would be a frame "
      f"count bound in disguise, which is the bug this replaced")
rec_feed_reset()
check("reset clears the backlog and the counters",
      rec_feed_stats()["raw_full"] == 0 and rec_feed_stats()["raw_backlog"] == 0
      and rec_feed_stats()["raw_backlog_mb"] == 0.0,
      str(rec_feed_stats()))
check("release() gives the budget back",
      rec_feed_put("raw", BIG, 1) is True
      and rec_feed_release("raw", BIG.nbytes) is None
      and rec_feed_stats()["raw_backlog_mb"] == 0.0,
      str(rec_feed_stats()))
rec_feed_reset()

# ── 3. the recorder has its own feeds, off the filter thread ────────
check("Q_raw is still single-slot (drop-oldest is right for filter/tracker)",
      Q_raw._item is None and hasattr(Q_raw, "reset_drops"))
MAIN = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
CAM = (ROOT / "app" / "camera.py").read_text(encoding="utf-8")
FILT = (ROOT / "app" / "filters.py").read_text(encoding="utf-8")

check("capture fans out to the raw feed", 'rec_feed_put("raw"' in CAM)
check("the filter fans out to the filtered feed", 'rec_feed_put("filtered"' in FILT)
check("capture enqueues the raw feed with the SAME stamped index",
      'rec_feed_put("raw", img, source_frame_n, t_grab_ns)' in CAM)
check("recording is no longer a bus subscriber",
      "def _on_frame_produced(" not in MAIN
      and 'bus.on("frame", _on_frame_produced)' not in MAIN)
check("data.csv is no longer a bus subscriber",
      'bus.on("frame", _datalogger.on_frame)' not in MAIN)
_drain = MAIN.split("def _drain_recording_feeds(")[1][:2500] if \
    "def _drain_recording_feeds(" in MAIN else ""
check("the recording path no longer consults the single-slot raw stash",
      "get_raw_frame()" not in _drain and "get_raw16_frame()" not in _drain)
check("a recording thread exists", hasattr(M, "start_recording_thread")
      and hasattr(M, "stop_recording_thread"))

# ── 4. end to end: the thread writes both files AND the CSV, 1:1 ───
import tempfile                                                  # noqa: E402
import csv                                                       # noqa: E402

N = 40
with tempfile.TemporaryDirectory() as td:
    session = Path(td)
    rs, ps = VideoSaver("raw"), VideoSaver("processed")
    rs.rec_mode = ps.rec_mode = "gray8"
    ok_r = rs.start(session / "raw.mkv", fps=30, width=48, height=64, is_16bit=False,
                    settings={"encoder": "ffv1", "bit_depth": "source"})
    ok_p = ps.start(session / "processed.mkv", fps=30, width=48, height=64,
                    is_16bit=False,
                    settings={"encoder": "ffv1", "bit_depth": "source"})
    check("both savers start", ok_r and ok_p, f"{rs.error or ''} {ps.error or ''}")

    M._raw_saver, M._proc_saver = rs, ps
    lg = DataLogger(str(session / "data.csv"), M._stage, M._filter_pipeline,
                    M._tracker_engine, state, state_lock)
    M._datalogger = lg
    M.start_recording_thread()
    with state_lock:
        state.recording = True
    rng = np.random.default_rng(7)
    sent = []
    for _ in range(N):
        f = rng.integers(0, 256, (64, 48), dtype=np.uint8)
        n = next_source_frame_n()
        sent.append(n)
        rec_feed_put("raw", f, n)
    with state_lock:
        state.recording = False
    M.stop_recording_thread()
    time.sleep(0.4)
    M._raw_saver = M._proc_saver = None
    lg.close({"frames": N, "rows": lg.rows_written})
    rs.stop()
    ps.stop()
    rs.write_sidecars(session)
    ps.write_sidecars(session)

    rst, pst = rs.stats(), ps.stats()
    check("raw captured EVERY frame handed to it", rst.get("captured") == N,
          f"captured={rst.get('captured')} of {N}")
    check("no frames discarded by either saver",
          rst.get("skipped") == 0 and pst.get("skipped") == 0)
    check("no frames refused at the spool",
          rst.get("dropped") == 0 and pst.get("dropped") == 0)
    check("no feed ever hit its bound", rec_feed_stats()["raw_full"] == 0,
          str(rec_feed_stats()))

    rows = list(csv.DictReader((session / "data.csv").open()))
    check("data.csv has one row per captured frame", len(rows) == N,
          f"{len(rows)} rows vs {N} frames")
    side = [int(l.split(",")[1]) for l in
            (session / "raw.frames.csv").read_text().splitlines()[1:]]
    check("the sidecar joins 1:1 to the captured frames", side == sent,
          f"{len(side)} sidecar rows vs {len(sent)} captured")
    check("the CSV's source_frame is the same sequence",
          [int(r["source_frame"]) for r in rows] == sent)
    check("written matches the sidecar", rst.get("written") == len(side),
          f"written={rst.get('written')} sidecar={len(side)}")

print(f"\n{'FAILED: ' + ', '.join(_fails) if _fails else 'phase 7H record semantics passed'}")
sys.exit(1 if _fails else 0)
