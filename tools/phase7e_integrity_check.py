#!/usr/bin/env python3
"""P7E: each thread's timings reconcile against its OWN total.

The bug this guards: after the thread split, `frame_total` measures the capture
thread alone while `ingest_frame` is recorded a thread later, so summing the
top-level rows and comparing to `frame_total` compared two different threads'
work. It reported `consistent: false` on a healthy pipeline -- and had it
reported `true`, that would have been worse, because it would have been
reconciling a coincidence.

A per-thread check is not a weaker version of the old one. It is the only
well-posed version: the threads run at different rates, so a capture "frame" and
a filter "frame" are not the same moment and their costs add to nothing.

Also asserts `source_frame` survives both thread hops, the other half of 7E's
exit criterion.

Run: python tools/phase7e_integrity_check.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

failures: list[str] = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok: {name}")
    else:
        failures.append(f"{name} {detail}")
        print(f"FAIL: {name} {detail}")


import numpy as np  # noqa: E402

from app import timings  # noqa: E402
import app.main as M  # noqa: E402
from app.state import Q_raw, Q_filt, next_source_frame_n  # noqa: E402
from app.trackers import ChannelTracker, LineGate  # noqa: E402
from app.filters import start_filter_thread, stop_filter_thread, get_pipeline  # noqa: E402

# ── 1. the three threads exist and are keyed ───────────────────────────
check("there is a thread key set for all three threads",
      set(timings._TOP_LEVEL_BY_THREAD) == {"capture", "filter", "tracker"},
      str(sorted(timings._TOP_LEVEL_BY_THREAD)))
check("each thread starts with an empty total",
      all(timings.thread_total_ms(t) == 0.0 for t in timings._TOP_LEVEL_BY_THREAD),
      "a non-zero here means state leaked between runs")
check("the capture turn is what Sum/Headroom is measured from",
      timings._TOP_LEVEL == timings._TOP_LEVEL_BY_THREAD["capture"])

# ── 2. drive the REAL pipeline ─────────────────────────────────────────
# A real VideoLoader thread for capture, so the capture rows are the ones the
# app records rather than rows this check writes itself -- asserting that rows
# it just wrote add up would prove nothing. Plus the real filter/tracker threads.
timings.reset()
tracker = ChannelTracker(
    name="P7E", type="array", threshold=128.0,
    start_gate=LineGate(name="Start", point_a=(8.0, 8.0), point_b=(8.0, 24.0)),
    end_gate=LineGate(name="End", point_a=(40.0, 8.0), point_b=(40.0, 24.0)))
M._tracker_engine.clear_all()
M._tracker_engine.add_tracker(tracker)

pipe = get_pipeline()
saved = [(f["name"], f["enabled"], dict(f["params"])) for f in pipe.as_list()]
for name, en, pr in saved:
    pipe.set(name, False, {})
pipe.set("invert", True, {})

Q_raw.clear()
Q_filt.clear()
start_filter_thread()
M.start_tracker_thread()
loader = None
try:
    clip = Path(__file__).resolve().parent.parent / "recordings" / "test.mkv"
    if clip.is_file():
        from app.camera import VideoLoader
        loader = VideoLoader(str(clip))
        loader.start()
    time.sleep(4.0)
finally:
    if loader is not None:
        loader.stop()
        loader.join(timeout=2.0)
    time.sleep(0.6)          # let filter/tracker drain behind it
    M.stop_tracker_thread()
    stop_filter_thread()
    for name, en, pr in saved:
        pipe.set(name, en, pr)
    M._tracker_engine.clear_all()

snap = timings.snapshot()
check("the capture rows were recorded", bool(snap.get("Capture")),
      f"groups: {sorted(snap)}")
check("all three threads produced a total",
      all(timings.thread_total_ms(t) > 0.0 for t in timings._TOP_LEVEL_BY_THREAD),
      str({t: timings.thread_total_ms(t)
           for t in timings._TOP_LEVEL_BY_THREAD}))

# ── 3. every thread reconciles against its own total ───────────────────
# 5% tolerance, matching the panel: tighter flaps on EMA noise between groups,
# looser would not catch a genuinely missing stage.
for thread in ("capture", "filter", "tracker"):
    want = timings.thread_total_ms(thread)
    got = timings.group_sum_ms(thread)
    if want <= 0.0:
        check(f"the {thread} thread ran and recorded a total", False,
              "no total row: the thread never produced one")
        continue
    check(f"the {thread} thread reconciles against its own total",
          abs(got - want) <= 0.05 * max(want, 0.001),
          f"rows sum to {got:.3f} ms, total says {want:.3f} ms")

# ── 4. cross-thread sums are never mixed ──────────────────────────────
check("a filter roll-up is not in the capture sum",
      "Filters" not in str(sorted(timings.top_level_rows("capture"))),
      str(sorted(timings.top_level_rows("capture"))))
check("no thread owns a Total row itself",
      all(not any(g == "Total" for g, _ in rows)
          for rows in timings._TOP_LEVEL_BY_THREAD.values()),
      "a Total row inside a thread's own set would double-count against itself")

# ── 5. the API reports per thread ─────────────────────────────────────
import asyncio  # noqa: E402

payload = asyncio.run(M.get_timings())
check("the API reports a verdict per thread",
      set(payload.get("thread_consistent", {})) == {"capture", "filter", "tracker"},
      str(payload.get("thread_consistent")))
check("the API reports each thread's turn cost",
      set(payload.get("thread_ms", {})) == {"capture", "filter", "tracker"},
      str(payload.get("thread_ms")))
check("the headline consistent flag follows the CAPTURE turn",
      payload["consistent"] is payload["thread_consistent"]["capture"],
      "Headroom is measured against the capture turn, so this is the verdict "
      "the operator's budget depends on")
ran = [t for t, v in payload["thread_consistent"].items() if v is not None]
check("every thread that ran reports a verdict, not None",
      set(ran) == {"capture", "filter", "tracker"}, f"ran={ran}")
check("no thread reports inconsistent on a healthy pipeline",
      all(payload["thread_consistent"][t] for t in ran),
      str(payload["thread_consistent"]))

# ── 6. source_frame survives both hops ────────────────────────────────
# The join key between data.csv rows and encoded frames. If it were re-minted
# downstream it would belong to a different frame than the one travelling with
# it, and every recorded row would join to the wrong measurement.
#
# The filter thread is restarted here: it was stopped above, and a frame put
# into a pool with no consumer arrives NOWHERE. An earlier version of this check
# made exactly that mistake and reported the index as lost when it had simply
# never been picked up.
start_filter_thread()
try:
    stamped = next_source_frame_n()
    Q_raw.put(np.full((32, 32), 5, np.uint8), stamped)
    deadline = time.time() + 3.0
    got_item = None
    while time.time() < deadline:
        got_item = Q_filt.take()
        if got_item is not None:
            break
        time.sleep(0.005)
    check("the index survives BOTH thread hops unchanged",
          got_item is not None and got_item[1] == stamped,
          f"stamped {stamped}, arrived "
          f"{got_item[1] if got_item else 'nothing (no consumer ran)'}")
finally:
    stop_filter_thread()

check("successive indices are gap-free and monotonic",
      [next_source_frame_n() for _ in range(5)]
      == list(range(stamped + 1, stamped + 6)),
      "a gap here would break the data.csv <-> video join")

print(f"\n{'FAILURES: ' + ', '.join(failures) if failures else 'phase 7E integrity checks passed'}")
sys.exit(1 if failures else 0)