#!/usr/bin/env python3
"""Deterministic checks on the timings registry.

The browser check proves the panel renders what the API sends. It cannot prove
the registry does the right thing with a row over time, because that depends on
real frames arriving in the right order. These three properties are cheap to
assert directly and were all real defects:

  * liveness  a row that stopped running must be reported as not live
  * reset     re-enabling a stage must not leave its old peak on screen
  * pruning   a row from an abandoned configuration must eventually disappear

The pruning one matters more than it looks. The registry only ever grew, so a
filter briefly set to ROI left a second row behind, permanently, and the panel
showed two rows both labelled "Histogram Mask" with no way to tell them apart.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import timings  # noqa: E402

failures: list[str] = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok: {name}")
    else:
        failures.append(f"{name} {detail}")
        print(f"FAIL: {name} {detail}")


# ── liveness ──────────────────────────────────────────────────────
timings.reset()
for _ in range(10):
    timings.record("Filters", "running", 1.0)
snap = timings.snapshot()
check("a row that ran this instant is live", snap["Filters"]["running"]["live"] is True)

# Advance the frame counter well past the window without recording anything.
timings._seq += timings.LIVE_FRAMES + 1
snap = timings.snapshot()
check("a row that has stopped running is not live",
      snap["Filters"]["running"]["live"] is False,
      str(snap["Filters"]["running"]))

# ── max reset on re-enable ─────────────────────────────────────────
timings.reset()
for _ in range(10):
    timings.record("Filters", "bursty", 50.0)   # an expensive configuration
peak = timings.snapshot()["Filters"]["bursty"]["max"]
check("the peak of the expensive configuration is recorded", peak >= 45, f"{peak}")

for _ in range(10):
    timings.record("Filters", "bursty", 1.0)    # back to cheap
timings.reset_row("Filters", "bursty")
after = timings.snapshot()["Filters"]["bursty"]
check("reset drops the peak from the previous configuration",
      after["max"] < 5, f"max {after['max']} still carries the old 50 ms peak")
check("reset marks the row not live until it actually runs again",
      after["live"] is False, str(after))

# ── pruning of abandoned rows ──────────────────────────────────────
timings.reset()
for _ in range(5):
    timings.record("Filters", "current", 1.0)
    timings.record("Filters", "abandoned", 1.0)
snap = timings.snapshot()
check("both rows are present while both are in use",
      "current" in snap["Filters"] and "abandoned" in snap["Filters"])

timings._data["Filters"]["abandoned"][5] -= timings.PRUNE_AFTER + 1
snap = timings.snapshot()
check("an abandoned row is pruned after the window",
      "abandoned" not in snap["Filters"], str(list(snap["Filters"])))
check("pruning does not remove a row still in use",
      "current" in snap["Filters"], str(list(snap["Filters"])))

# ── Sum and Headroom reconcile ─────────────────────────────────────
# The 100 fps example from the panel, as data. 10 ms interval, 4 ms of file
# decode, 3.5 ms of processing.
#
# The panel displayed Sum 7.5 (everything) and Headroom 6.5 (10 - 3.5, decode
# forgiven), so the two rows did not subtract to the interval the operator could
# see above them. Sum must now be our_work, making 3.5 + 6.5 == 10.0 exactly.
import app.main as m  # noqa: E402


def _row(group, key, ms, applies=True):
    return {"group": group, "key": key, "ms": ms, "applies": applies}


def _budget(rows, fps):
    parts, our_work = m._sums(rows)
    allowance = round(1000.0 / fps, 2)
    return parts, our_work, allowance, round(allowance - our_work, 2)


# P7E: these fixtures now describe the CAPTURE turn only. Before the thread
# split there was one set of rows for the whole pipeline; capture, filter and
# tracker now each have their own, and a figure reconciled against a total from
# a different thread is not a weaker check -- it is a meaningless one. The
# per-thread reconciliation itself is asserted below and in
# tools/phase7e_integrity_check.py.
file_rows = [
    _row("Capture", "decode", 4.0),
    _row("Capture", "grab", None),          # the counterpart, never run here
    _row("Capture", "handoff", 0.05),
    _row("Filters", "ingest_frame", 3.5),   # a DIFFERENT thread's roll-up
    _row("Filters", "roi_copy", 1.0),      # nested: must not double-count
    _row("Total", "frame_total", 7.5),     # nested: must not double-count
]
parts, our_work, allowance, headroom = _budget(file_rows, 100)
check("parts is the capture turn", abs(parts - 4.05) < 1e-6, f"{parts}")
check("our_work excludes file decode", abs(our_work - 0.05) < 1e-6, f"{our_work}")
check("Sum + Headroom equals the frame interval",
      abs(our_work + headroom - allowance) < 1e-9,
      f"sum={our_work} headroom={headroom} allowance={allowance}")
check("the reconciled figures are 0.05 and 9.95, not 4.05 and 9.95",
      abs(our_work - 0.05) < 1e-6 and abs(headroom - 9.95) < 1e-6,
      f"sum={our_work} headroom={headroom}")

# Same property on the camera, where the excluded row is grab rather than
# decode. Reconciliation has to be a property of the panel, not something that
# happens to hold on files.
live_rows = [
    _row("Capture", "grab", 6.06),
    _row("Capture", "handoff", 0.02),
]
parts, our_work, allowance, headroom = _budget(live_rows, 165)
check("our_work excludes camera grab", abs(our_work - 0.02) < 1e-6, f"{our_work}")
check("Sum + Headroom reconciles on the live path too",
      abs(our_work + headroom - allowance) < 1e-9,
      f"sum={our_work} headroom={headroom} allowance={allowance}")

# Over budget must go NEGATIVE, not clamp to zero. A headroom floored at 0
# would read as "fine" at exactly the moment frames start dropping.
# -4.0, not -8.0: the 4.0 ms decode row is the SOURCE and is excluded from the
# budget, so only the 14.0 ms handoff is charged against the 10.0 ms interval.
_, our_work, allowance, headroom = _budget(
    [_row("Capture", "decode", 4.0), _row("Capture", "handoff", 14.0)], 100)
check("headroom goes negative when work exceeds the interval",
      headroom < 0 and abs(headroom - -4.0) < 1e-9, f"headroom={headroom}")

# A row that does not apply to this source must not be counted at all. This is
# the camera-to-file switch that once summed 11.1 ms of grab+decode against a
# 6.0 ms total.
parts, our_work, _, _ = _budget(
    [_row("Capture", "decode", 4.0),
     _row("Capture", "grab", 6.0, applies=False),
     _row("Capture", "handoff", 0.03)], 100)
check("a source row that does not apply is left out of both sums",
      abs(parts - 4.03) < 1e-6 and abs(our_work - 0.03) < 1e-6,
      f"parts={parts} our_work={our_work}")

# ── per-thread reconciliation (P7E) ────────────────────────────────────
# The row set is keyed by thread, so a filter roll-up must NOT land in the
# capture sum. Before the split it was one flat set and this could not happen;
# after it, getting this wrong is silent -- the number would simply be larger.
other_thread_rows = [
    _row("Capture", "grab", 6.0),
    _row("Capture", "handoff", 0.02),
    _row("Filters", "ingest_frame", 3.5),
    _row("Total", "filter_total", 3.5),
    _row("Tracking", "Array1", 1.2),
    _row("Total", "track_total", 1.2),
]
parts, our_work, _, _ = _budget(other_thread_rows, 165)
check("another thread's roll-up is not folded into the capture sum",
      abs(parts - 6.02) < 1e-6 and abs(our_work - 0.02) < 1e-6,
      f"parts={parts} our_work={our_work}")

check("each thread is mapped to exactly one total row",
      len(set(timings._TOTAL_BY_THREAD.values())) == len(timings._TOTAL_BY_THREAD))
check("a row belongs to at most one thread",
      timings.thread_of("Capture", "grab") == timings._THREAD_CAPTURE
      and timings.thread_of("Filters", "ingest_frame") == timings._THREAD_FILTER
      and timings.thread_of("Tracking", "Array1") == timings._THREAD_TRACKER)
check("a nested row belongs to no thread",
      timings.thread_of("Filters", "roi_copy") is None,
      "roi_copy nests inside ingest_frame; counting it would double-count")
check("the capture whitelist is what Sum/Headroom is measured from",
      timings._TOP_LEVEL == timings._TOP_LEVEL_BY_THREAD[timings._THREAD_CAPTURE])

print(f"\n{'FAILURES: ' + ', '.join(failures) if failures else 'timings unit checks passed'}")
sys.exit(1 if failures else 0)
