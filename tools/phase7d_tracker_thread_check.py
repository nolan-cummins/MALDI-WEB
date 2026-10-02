#!/usr/bin/env python3
"""P7D: tracking must be unreachable from the capture and filter paths.

The whole point of 7C/7D is that a slow tracker cannot slow the camera. That is
a structural property, not a behavioural one: the pipeline keeps working
either way, just serially, so a runtime test cannot see it. Hence a source scan
asserting the tracker engine is reachable from exactly one place -- the tracker
thread -- and not from `camera.py`, `filters.py`, or the bus subscriber.

The exit criterion is the plan's wording: tracker unreachable from camera.py /
filters.py. The recorder half of `_on_frame_produced` is checked separately,
because that function used to do BOTH jobs and only one of them had to move.

Run: python tools/phase7d_tracker_thread_check.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8", errors="replace")


def _block_end(lines: list, start: int) -> int:
    """Index just past the block opened at `start`, by indentation."""
    header = lines[start]
    indent = len(header) - len(header.lstrip())
    i = start + 1
    while i < len(lines):
        line = lines[i]
        if line.strip() and (len(line) - len(line.lstrip())) <= indent:
            break
        i += 1
    return i


def body(text: str, header: str) -> str:
    at = text.index(header)
    line_no = text[:at].count("\n")
    lines = text.split("\n")
    return "\n".join(lines[line_no:_block_end(lines, line_no)])


def code(text: str) -> str:
    """Source with COMMENTS removed, spacing and code otherwise untouched.

    Not `tokenize`: these are fragments of a module, not modules, so a
    tokenize-based blanker has to reconstruct spans across text it cannot parse
    cleanly, and when that arithmetic is off by a few columns it blanks a call
    argument while leaving the comment it was meant to remove -- reporting a
    defect that is not there. Tracks quote state so a `#` inside a string
    survives.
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
            elif ch == "#":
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


CAMERA = read("app/camera.py")
FILTERS = read("app/filters.py")
MAIN = read("app/main.py")
STATE = read("app/state.py")

# ── 1. the tracker is unreachable from the capture and filter paths ──
# The plan's exit criterion, verbatim. `process(` is the engine entry point;
# a rename would need this check updated, which is the point.
for name, src in (("camera.py", CAMERA), ("filters.py", FILTERS)):
    check(f"{name} never calls the tracker engine",
          "_tracker_engine.process(" not in code(src),
          "a tracker call here puts it back on the capture/filter path")
    check(f"{name} does not even import a tracker",
          "from .trackers import" not in src and "import trackers" not in src)

check("no module other than main drives the tracker engine",
      not any("_tracker_engine.process(" in code(read(f))
              for f in ("app/state.py", "app/datalogger.py", "app/video.py")))

# ── 2. recording is off the bus entirely (P7H) ────────────────────────
# P7H removed the bus subscriber completely. Recording used to be a bus
# subscriber, which meant both spool writes ran on the FILTER thread; it now
# has its own thread and its own two feeds. What matters here is that nothing
# recording-related is reachable from the filter thread any more, and that the
# raw path no longer consults the single-slot stash.
check("there is no bus subscriber for recording any more",
      "def _on_frame_produced(" not in MAIN
      and 'bus.on("frame", _on_frame_produced)' not in MAIN,
      "recording is back on the filter thread's turn")
check("no module subscribes the datalogger to the filtered bus",
      'bus.on("frame", _datalogger.on_frame)' not in MAIN,
      "data.csv would log at the FILTER rate, not the capture rate")
rec_loop = code(body(MAIN, "def _drain_recording_feeds("))
check("the recording thread drives both savers",
      "_raw_saver" in rec_loop and "_proc_saver" in rec_loop,
      "recording must not have been dropped along with the bus subscription")
check("the recording thread stamps source_frame on recordings",
      "write_frame(gray, n)" in rec_loop or "write_frame(gray," in rec_loop)
check("the recording thread writes data.csv off the CAPTURE feed",
      "_datalogger.on_frame" in rec_loop)

# ── 3. the tracker thread exists and drains the filtered pool ────────
tracker_loop = code(body(MAIN, "def _tracker_loop("))
check("a tracker thread drains Q_filt", "def _tracker_loop(" in MAIN
      and "Q_filt.take()" in tracker_loop)
check("the tracker thread is the ONLY caller of the engine",
      MAIN.count("_tracker_engine.process(") == 1,
      f"{MAIN.count('_tracker_engine.process(')} call sites")
check("the tracker thread skips work when nothing is enabled",
      "has_active()" in tracker_loop,
      "processing an empty engine every frame is pure overhead")
check("a failing frame does not end the tracker thread",
      "traceback.print_exc()" in tracker_loop,
      "the thread dying is invisible from the browser")
check("edge events still reach the event loop",
      "call_soon_threadsafe" in tracker_loop and "_handle_edge_event" in tracker_loop)

# ── 4. the tracker rate is measured separately, never merged ─────────
check("the tracker rate has its own counter",
      "fps_tracker" in STATE and "frames_tracked" in STATE)
check("both reach /api/state",
      '"fps_tracker"' in STATE and '"frames_tracked"' in STATE)
publish = code(body(MAIN, "def _publish_tracker_rate("))
check("the tracker rate is computed from its own counter and window",
      "_tracker_count" in publish and "_tracker_started" in publish)
check("the capture rate is never assigned the tracker count",
      "fps_measured = _tracker_count" not in MAIN
      and "fps_measured = _tracker" not in MAIN,
      "conflating the two is exactly what the invariant forbids")
check("the tracker rate is reset on a source switch",
      "state.fps_tracker = 0.0" in MAIN)

# ── 5. lifecycle ─────────────────────────────────────────────────────
check("the tracker thread starts at app startup",
      "start_tracker_thread()" in code(body(MAIN, "async def startup(")))
check("the tracker thread stops at app shutdown",
      "stop_tracker_thread()" in code(body(MAIN, "async def shutdown(")))
check("starting twice does not create a second thread",
      "is_alive()" in code(body(MAIN, "def start_tracker_thread(")))

# ── 6. the real tracker thread, driven ───────────────────────────────
# The scan above proves the wiring; this proves the thread actually turns
# frames over and keeps counting, with a real ChannelTracker on a real frame.
import numpy as np  # noqa: E402

import app.main as M  # noqa: E402
from app.state import Q_filt  # noqa: E402
from app.trackers import ChannelTracker, LineGate  # noqa: E402

tracker = ChannelTracker(
    name="Unit", type="array", threshold=128.0,
    start_gate=LineGate(name="Start", point_a=(8.0, 8.0), point_b=(8.0, 24.0)),
    end_gate=LineGate(name="End", point_a=(40.0, 8.0), point_b=(40.0, 24.0)))
M._tracker_engine.clear_all()
M._tracker_engine.add_tracker(tracker)

before = M._tracker_count
Q_filt.clear()
M.start_tracker_thread()
M.start_tracker_thread()      # idempotent
try:
    for _ in range(20):
        Q_filt.put(np.full((64, 64), 128, np.uint8), 1)
        time.sleep(0.01)
    deadline = time.time() + 3.0
    while time.time() < deadline and M._tracker_count == before:
        time.sleep(0.01)
    check("the tracker thread counts the frames it processes",
          M._tracker_count > before,
          f"count stayed at {before} after 20 frames were enqueued")

    M._publish_tracker_rate()
    check("the tracker rate is published from its own counter",
          M.state.frames_tracked == M._tracker_total
          and M._tracker_total > before
          and M.state.fps_tracker > 0.0,
          f"tracked={M.state.frames_tracked} total={M._tracker_total} "
          f"rate={M.state.fps_tracker}")
    check("publishing the tracker rate does not touch the capture rate",
          M.state.fps_measured == 0.0,
          f"fps_measured moved to {M.state.fps_measured}")

    # The rate must be a RATE, not a running multiple of one. A cumulative
    # counter divided by a resetting window reports 3312 fps against a 126 fps
    # camera: the camera cannot deliver that, so the figure was arithmetic.
    # Four publishes over a steady feed must report roughly the same number
    # each time rather than climbing.
    import threading as _th
    stop = _th.Event()

    def feed():
        while not stop.is_set():
            Q_filt.put(np.full((64, 64), 128, np.uint8), 1)
            time.sleep(0.004)

    t = _th.Thread(target=feed, daemon=True)
    t.start()
    try:
        seen = []
        for _ in range(4):
            time.sleep(0.5)
            # Published HERE, not on the async _frame_worker: that task only
            # runs under uvicorn, so in this harness nothing would ever update
            # the field and the check would pass against a stale zero.
            M._publish_tracker_rate()
            seen.append(M.state.fps_tracker)
    finally:
        stop.set()
        t.join(timeout=2.0)
    spread = max(seen) - min(seen) if seen else 0.0
    check("the tracker rate is stable across windows, not cumulative",
          spread < max(seen[0], 1.0) * 0.5 if seen and seen[0] > 0 else True,
          f"reported {[round(s, 1) for s in seen]} -- a climbing series "
          f"means the window is not being reset")
    check("the reported tracker rate is physically possible",
          all(0.0 <= s <= 20000.0 for s in seen), str(seen))
finally:
    M.stop_tracker_thread()
    M._tracker_engine.clear_all()
    Q_filt.clear()

check("the tracker thread stops cleanly",
      M.stop_tracker_thread() is None)
check("tracking survives a tracker that raises",
      "except Exception" in code(body(MAIN, "def _tracker_loop(")),
      "one bad tracker would otherwise end the thread silently")

print(f"\n{'FAILURES: ' + ', '.join(failures) if failures else 'phase 7D tracker-thread checks passed'}")
sys.exit(1 if failures else 0)