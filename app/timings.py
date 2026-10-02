"""Per-frame latency accounting for the capture thread.

Why this exists
---------------
The question it answers is always the same one: *what is the capture thread
spending its time on?* That is easy to get wrong and expensive to guess. During
the investigation behind this module a benchmark that conflated the camera's
frame-arrival interval with our own processing cost reported a bogus "hardware
ceiling" and nearly sent the optimisation work in the wrong direction. The
distinction that matters is:

    capture  , how long the SOURCE took to produce a frame (camera grab, or
               file decode). Not ours to optimise.
    processing , everything we do to that frame before it is published.
               This is what latency work can actually change.

`grab` and `decode` are therefore deliberately separate rows and never merged
into one "capture" number. See the Capture group in `snapshot()`.

Cost on the hot path
--------------------
`record()` is called from the capture thread ~12 times per frame. It is a dict
lookup, a multiply-add and two attribute stores , roughly 0.6 us for a whole
frame, about 0.006% of a 10 ms budget. That is cheap enough to leave permanently
enabled rather than gating behind a "is anyone watching" flag, which would make
the numbers depend on whether a browser happened to be connected and so quietly
destroy their comparability.

Locking
-------
There is deliberately NO lock. The only mutable state is `_data`, replaced
wholesale by a single rebind, which is atomic under the GIL. A lock here would
add contention to precisely the path being measured, and the measured operations
are all short enough that a reader either sees the whole old snapshot or the
whole new one.

Smoothing
---------
A single frame is noise: page faults, a GC pause, a scheduler preemption, the
first call into a lazily-loaded code path. Reporting the raw last value makes
the panel unreadable. Each entry carries an exponential moving average (the
headline number) plus `last` and `max`, so a genuinely recurring cost is still
visible rather than averaged away.

The em-dash rule
----------------
A row that did not run is reported as absent from the snapshot, NOT as 0.0.
"Not applicable" and "costless" are different facts, and a panel that conflates
them will confidently report that a stage is free when it is actually being
skipped. `snapshot()` therefore only contains keys that have been recorded at
least once; the UI renders a missing key as an em-dash.
"""
from __future__ import annotations

import threading
import time

# Guards key creation in _data. record() appends keys from whichever thread
# runs a stage first; snapshot() copies the registry under this lock (see the
# M1 note there -- the filter thread once died iterating while the proc thread
# added a new key).
_lock = threading.Lock()

# Smoothing factor for the headline number. Low enough to be readable, high
# enough that a filter the operator just toggled shows its new cost promptly.
_EMA_ALPHA = 0.15

# group -> item -> [ema_ms, last_ms, max_ms, count, last_seq]
_data: dict[str, dict[str, list]] = {}

# Monotonic frame counter, bumped once per frame by the capture loop. Every
# record() call made while processing frame N therefore stamps N, which is what
# liveness is derived from. Using a shared counter rather than threading the
# frame number through all ~22 record() call sites keeps the hot path and every
# existing call site untouched.
_seq = 0

# A row that has not run within this many frames is reported as not live. Five
# frames is ~50 ms at 166 fps, long enough that a single late frame or a
# scheduler preemption does not make a healthy stage flicker to "off", and short
# enough that toggling a filter looks immediate.
LIVE_FRAMES = 5

# How long a row survives without running. Longer than LIVE_FRAMES, so a filter
# that has just been switched off still shows "off" long enough to be seen, but
# short enough that rows from an abandoned configuration do not accumulate for
# the rest of the session.
#
# Without this the registry only ever grows: a filter that was briefly set to
# ROI left a "histogram_mask (roi)" row behind forever, so the panel showed two
# rows both labelled "Histogram Mask", one of them a single frame from a
# configuration that had not been in effect for an hour. A counter that only
# goes up is not a measurement of the current setup.
PRUNE_AFTER = 30.0


def tick() -> None:
    """Advance the frame counter. Called once per frame by the capture loop.

    Must be called at the START of each frame, before any record() for it, so
    that a stage recording early in frame N and one recording late in frame N
    both stamp the same N.
    """
    global _seq
    _seq += 1


def seq() -> int:
    return _seq


# Wall-clock at which the most recent record() happened. Lets the UI show how
# fresh the numbers are, and lets a check assert the producer is actually
# running rather than reading a stale snapshot.
_last_update = 0.0


def record(group: str, name: str, ms: float) -> None:
    """Add one observation. Hot path , keep this free of anything expensive."""
    global _last_update
    _last_update = time.time()
    # Double-checked locking: lock only when inserting a new group or metric name.
    # Steady state executes with zero lock acquisitions across all threads.
    entry = _data.get(group)
    if entry is None:
        with _lock:
            entry = _data.get(group)
            if entry is None:
                entry = _data[group] = {}
    slot = entry.get(name)
    if slot is None:
        with _lock:
            slot = entry.get(name)
            if slot is None:
                entry[name] = [ms, ms, ms, 1, _seq, _last_update]
                return
    slot[0] += _EMA_ALPHA * (ms - slot[0])   # EMA
    slot[1] = ms                              # last
    slot[4] = _seq                            # frame this was last seen on
    slot[5] = _last_update                    # when, for pruning
    if ms > slot[2]:
        slot[2] = ms                          # max
    slot[3] += 1


class timer:
    """Context manager: `with timer("Filters", "histogram_mask"): ...`

    Exists so instrumentation cannot leak into the measured region by accident
    , the start stamp is taken on __enter__ and the record on __exit__, so the
    only thing between them is the code you actually meant to measure.
    """

    __slots__ = ("group", "name", "_t0")

    def __init__(self, group: str, name: str):
        self.group = group
        self.name = name
        self._t0 = 0.0

    def __enter__(self) -> "timer":
        self._t0 = time.perf_counter()
        return self

    def __exit__(self, *exc) -> bool:
        record(self.group, self.name, (time.perf_counter() - self._t0) * 1000.0)
        return False


def snapshot() -> dict:
    """A consistent, JSON-ready view of every group.

    Rounded to 3 decimals: enough to see a 0.05 ms filter against a 6 ms one,
    and it keeps the 30 Hz payload small.

    Each entry also carries `live`, false once the row has not run for
    LIVE_FRAMES frames. This is what stops the panel from freezing a number
    belonging to a stage that is no longer running: turning a filter off left
    its last value on screen indefinitely, which reads as "this costs 0.222 ms"
    when the truth is that it is not running at all.
    """
    now = _seq
    wall = time.time()
    # M1: this used to iterate _data.items() directly. With the recording
    # threads adding NEW keys at runtime (proc_csvwait/proc_compose/... from
    # the raw and proc threads, each on its own first frame) the dict changed
    # size mid-iteration and the FILTER THREAD -- the caller at filters.py
    # apply() -- DIED with RuntimeError, taking the whole pipeline down.
    # Copy the group keys under the lock; the inner dict is only ever mutated
    # by adding keys, never removed, so a shallow per-group copy is safe.
    with _lock:
        groups = {group: dict(items) for group, items in _data.items()}
    return {
        group: {
            name: {"ms": round(s[0], 3), "last": round(s[1], 3),
                   "max": round(s[2], 3), "n": s[3],
                   "live": (now - s[4]) <= LIVE_FRAMES}
            for name, s in items.items()
            # Pruned here rather than in _data: the snapshot is the only reader
            # that cares, and mutating the shared registry from a 30 Hz poll
            # would race the capture thread.
            if wall - s[5] <= PRUNE_AFTER
        }
        for group, items in groups.items()
    }


def total_ms() -> float:
    """Headline cost of one full frame, or 0.0 if nothing has been recorded."""
    frame = _data.get("Total", {}).get("frame_total")
    return round(frame[0], 3) if frame else 0.0


# The stages that together make up one whole turn of ONE thread. Everything
# else recorded is nested inside one of these and would double-count if summed
# alongside them.
#
# P7E: this was a single flat set, which only worked while capture, filtering,
# tracking and recording all ran on one thread. They no longer do -- capture
# hands the frame to a pool and returns, so `frame_total` now measures grab plus
# enqueue while `ingest_frame` is recorded a thread later. Adding those two
# together produced a number that describes no turn of any loop, which is why
# the panel's own self-check started reporting `consistent: false`.
#
# So it is keyed BY THREAD, and each thread reconciles against its own total.
# Summing across threads is not merely inaccurate, it is meaningless: the
# threads run at different rates, so a "frame" of capture work and a "frame" of
# filter work do not correspond to the same moment in time.
#
# Kept as explicit whitelists rather than exclusion lists: a new row added later
# defaults to NOT being part of any total, which is the safe failure (the
# self-check complains) rather than a silent double-count.
_THREAD_CAPTURE = "capture"
_THREAD_FILTER = "filter"
_THREAD_TRACKER = "tracker"

_TOP_LEVEL_BY_THREAD = {
    _THREAD_CAPTURE: {
        ("Capture", "grab"),       # camera transfer + pylon unpack
        ("Capture", "decode"),     # file decode (mutually exclusive with grab)
        ("Capture", "handoff"),    # the pool put: what the capture thread costs
    },
    _THREAD_FILTER: {
        ("Filters", "ingest_frame"),   # roll-up: filter chain + publish
    },
    _THREAD_TRACKER: {
        # One row PER tracker plus the shared grey conversion. The names are
        # dynamic (one per configured tracker), so this matches by group.
        ("Tracking", "*"),
    },
}

# The total row each thread reconciles against.
_TOTAL_BY_THREAD = {
    _THREAD_CAPTURE: ("Total", "frame_total"),
    _THREAD_FILTER: ("Total", "filter_total"),
    _THREAD_TRACKER: ("Total", "track_total"),
}

# Retained for callers that only care about the capture turn -- which is the one
# that predicts whether the camera drops frames, and therefore the only one that
# belongs in the Headroom budget.
_TOP_LEVEL = _TOP_LEVEL_BY_THREAD[_THREAD_CAPTURE]


# Rows that are recorded INSIDE a top-level row and must never be summed
# alongside it. `wall_detect` is timed inside `_channel_walls`, which runs
# inside `tracker.evaluate()`, which is itself timed as `Tracking/<name>` -- so
# without this it is counted twice, once as its own row and once inside its
# parent. The tracker group matches by wildcard (one row per configured tracker,
# and their names are dynamic), which makes an explicit exclusion necessary: a
# wildcard cannot express "everything except these".
_NESTED_ROWS = frozenset({
    ("Tracking", "wall_detect"),
})


def thread_of(group: str, key: str) -> str | None:
    """Which thread records this row, or None if it is nested in one."""
    if (group, key) in _NESTED_ROWS:
        return None
    for thread, rows in _TOP_LEVEL_BY_THREAD.items():
        if (group, key) in rows or (group, "*") in rows:
            return thread
    return None


def top_level_rows(thread: str) -> set:
    return _TOP_LEVEL_BY_THREAD.get(thread, set())


def group_sum_ms(thread: str | None = None) -> float:
    """Sum of one thread's top-level rows, or every thread's if unnamed.

    P7E: this used to return one number that had to reconcile against
    `frame_total`. With capture, filter and tracker on separate threads that is
    not a well-posed question -- see `_TOP_LEVEL_BY_THREAD`. It now reconciles
    per thread, so a disagreement means one thread has an unaccounted stage
    rather than the whole panel looking vaguely wrong.

    The sum is over that thread's TOP-LEVEL stages only, because the rows nest:

        frame_total                 (capture thread)
          grab            (source)
          handoff         (the pool put)

        filter_total                (filter thread)
          ingest_frame  ── the filter rows, the publish

        track_total                 (tracker thread)
          to_gray
          Array1, Array2, ...       (one row per tracker)

    So `ingest_frame` is a roll-up covering rows that are themselves measured,
    and counting both would double-count -- which is the defect this whole
    mechanism exists to catch.
    """
    return round(sum(
        s[0]
        for group, items in _data.items()
        for name, s in items.items()
        if thread_of(group, name) == thread
    ), 3)


def thread_total_ms(thread: str) -> float:
    """The total row for a thread, or 0.0 when it has not run yet."""
    row = _TOTAL_BY_THREAD.get(thread)
    if not row:
        return 0.0
    entry = _data.get(row[0], {}).get(row[1])
    return round(entry[0], 3) if entry else 0.0


def reset_row(group: str, name: str) -> None:
    """Clear one row's peak (and mark it stale) when its stage is re-enabled.

    Without this, toggling a filter off and on again leaves `max` at whatever
    peak it reached the last time it ran, and the panel presents that as the
    current worst case. It is a peak from a configuration that is no longer in
    effect, so it is worse than no number at all.

    Deliberately does not clear the row: the row stays present so the UI can
    render it as `off` and then return to a number, rather than the row
    vanishing and reappearing.
    """
    entry = _data.get(group)
    if not entry:
        return
    slot = entry.get(name)
    if slot is not None:
        slot[2] = slot[1]   # max := last, so the new session starts from now
        slot[4] = -10 ** 9  # force "not live" until the stage actually runs


def age_seconds() -> float:
    """Seconds since the last record, or -1.0 if nothing has ever run."""
    return round(time.time() - _last_update, 2) if _last_update else -1.0


def reset() -> None:
    """Drop all history. Used by tests and when the source is swapped, so one
    source's numbers are never presented as another's."""
    global _last_update
    _data.clear()
    _last_update = 0.0
