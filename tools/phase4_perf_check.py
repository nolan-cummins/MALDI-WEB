#!/usr/bin/env python3
"""P4 performance guard: the producer hot path must stay under the frame budget.

Regression context (measured on test.mkv, 1936x1216 @ 100 fps):
  decode 8.12 ms + frame.copy() 2.20 ms + resize 0.25 ms + imencode 3.31 ms
  = 13.9 ms/frame -> 72 fps, and the UI still displayed the nominal 100.

These assertions lock in the three fixes:
  1. update_latest_frame must not copy (7 MB memcpy on the hot path)
  2. the display JPEG must be gated on there being a consumer
  3. the display JPEG must be cadence-capped, not produced per source frame
and that the video source publishes a *measured* rate distinct from nominal.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = (ROOT / "app" / "state.py").read_text()
CAMERA = (ROOT / "app" / "camera.py").read_text()
MAIN = (ROOT / "app" / "main.py").read_text()

failures = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok: {name}")
    else:
        failures.append(f"{name} {detail}")
        print(f"FAIL: {name} {detail}")


def body(text, header):
    """Return the source of the function whose def line contains `header`."""
    start = text.index(header)
    nxt = text.find("\ndef ", start)
    nxt2 = text.find("\nclass ", start)
    ends = [e for e in (nxt, nxt2) if e != -1]
    return text[start: min(ends) if ends else len(text)]


# 1. no 7 MB copy on the hot path
ulf = body(STATE, "def update_latest_frame(")
check("update_latest_frame stores a reference, not a copy",
      ".copy()" not in ulf,
      f"found .copy() in {ulf.strip()[:80]!r}")

# 2. JPEG encode happens off the capture thread, on its own cadence
enc = body(STATE, "def _encode_display_jpeg(")
tick = body(STATE, "def _display_tick_loop(")
check("producer path performs no JPEG encode",
      "imencode" not in body(STATE, "def update_latest_frame(")
      and "imencode" not in body(STATE, "def broadcast_frame("),
      "JPEG encode leaked back onto the capture path")
check("display encode lives in a dedicated ticker thread",
      "def _display_tick_loop(" in STATE and "name=\"display-ticker\"" in STATE)

# 3. the ticker only runs while somebody is watching
ensure = body(STATE, "def _ensure_display_ticker(")
check("ticker is started for the first consumer",
      "_ensure_display_ticker()" in STATE)
check("ticker start is guarded against a double thread",
      "is_alive()" in ensure and "return" in ensure)

# 4. the observation cadence is a named constant, not a magic number
check("display cadence is a named constant", "DISPLAY_HZ = " in STATE)
check("ticker waits on the cadence constant",
      "DISPLAY_INTERVAL" in tick and "1.0 / DISPLAY_HZ" in STATE)

# consumer accounting is registered on both display paths
check("WS frame queues count as consumers", "_bump_frame_consumers(1)" in STATE)
check("MJPEG route registers a consumer",
      "register_frame_consumer()" in MAIN and "unregister_frame_consumer()" in MAIN)

# 5. cadence cap must actually reach the wire: no duplicate deliveries
check("display snapshot exposes an encode version", "def get_display_snapshot()" in STATE)
check("version advances only on a real encode",
      "_display_jpeg_version += 1" in enc)
check("WS fan-out suppresses already-sent versions",
      "_last_fanned_version" in STATE and "version == _last_fanned_version" in STATE)
# The ticker, not the version, is the rate limiter for MJPEG: a held (paused)
# frame re-publishes at the display cadence with an UNCHANGED version, so
# per-client version dedup would silence the stream. Ticking is the contract.
check("ticker emits one display_tick per cadence interval",
      'bus.emit("display_tick"' in tick and "DISPLAY_INTERVAL" in tick)
check("held frames keep re-publishing while the source is idle",
      "source_is_deliberately_idle()" in tick)
check("idle is only true for a paused video, not a stalled one",
      "def source_is_deliberately_idle()" in STATE
      and "state.video_paused" in body(STATE, "def source_is_deliberately_idle(")
      and "stale" not in body(STATE, "def source_is_deliberately_idle(").lower())
check("MJPEG fans out from the tick, not the per-frame frame event",
      'bus.on("display_tick", forward)' in MAIN)
check("MJPEG does not dedup on version (would silence paused replay)",
      "last_sent" not in MAIN)
run = body(CAMERA, "    def run(self):", ) if False else CAMERA[CAMERA.index("class VideoLoader"):]
check("video measures its own frame rate", "fps_measured = measure_frames / window" in run)
check("video no longer forces measured == nominal",
      "fps_measured = self.fps" not in run)
check("nominal is still published", "fps_nominal = self.fps" in run)

# the UI must not blindly display the nominal rate
APP = (ROOT / "static" / "app.js").read_text()
check("UI prefers measured fps", "st.fps_measured" in APP)
check("UI flags a lagging source", "lagging" in APP)

if failures:
    print(f"\n{len(failures)} performance guard(s) failed")
    sys.exit(1)
print("phase4-performance-check-ok")
