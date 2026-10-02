# Architecture

## Frame path

Five threads. Each exists because moving work off the one before it was worth a
thread hop.

```
CAPTURE THREAD        Q_raw            FILTER THREAD        Q_filt        TRACKER THREAD
(app/camera.py)  ─────► (1 slot) ──────► (app/filters.py) ──► (1 slot) ──► (app/main.py)
grab, stamp            drop-oldest      apply pipeline,       drop-oldest   evaluate gates
source_frame_n                         broadcast to UI
     │                                                             │
     │ rec_feed_put("raw")                                         │
     ▼                                                             │
 Q_rec_raw (4 GB)          Q_rec_filt (4 GB) ◄── rec_feed_put("filtered")
     │                            │
     │ RAW THREAD                 │ PROCESSED THREAD
     ▼                            ▼
 raw.mkv + data.csv         processed.mkv
```

`source_frame_n` is stamped at the grab, on the capture thread, and rides
through unchanged. **It is the only join key between a data.csv row and an
encoded video frame**, so every producer stamps it.

Note the asymmetry in where the two recorder feeds are fed from — the raw feed
straight off the capture thread, the filtered feed off the filter thread. That is
the reason `processed.mkv` is sparse, and it is deliberate. See below.

## Two queue designs, deliberately different

`Q_raw` and `Q_filt` are `FramePool`: **one slot, drop-oldest**. The slot holds a
*reference* to the array the capture thread already allocated, so the hand-off is
a pointer store rather than a 2.35 MB memcpy. The live view is a "show me the
newest thing" system, where a stale frame is worse than a missing one.

`Q_rec_raw` and `Q_rec_filt` are ordinary queues bounded by **bytes** (4 GB) and
frames (4096). Recording needs every frame, so drop-oldest is structurally wrong
here. When the bound is hit the frame is **refused and counted** — never silently
discarded. See [RECORDING.md](RECORDING.md).

## Why the two outputs diverge, and why that is the design

This is the part that looks like a bug and is not, so it is worth stating
plainly.

**Both feeds are handed a frame, but they are handed it from different threads,
and only one of those threads sits downstream of a drop.**

```
capture thread  ──► rec_feed_put("raw", ...)        directly from the grab
                  └─► Q_raw (1 slot, drop-oldest)

filter thread   ◄── Q_raw                            so it only ever sees
                  ├─► rec_feed_put("filtered", ...)      what survived Q_raw
                  └─► Q_filt (1 slot, drop-oldest)
```

The raw feed is fanned out on the capture thread, immediately after the grab, so
it sees every captured frame. The filtered feed is fanned out on the *filter*
thread, which consumes a single-slot drop-oldest pool. When the filter thread
falls behind, `Q_raw` drops the frame in flight — and that frame is then never
*offered* to the filtered feed, so it cannot appear in `filtered_full`.

For the live view this is exactly right: an operator wants the newest frame, and
a stale one is worse than a missing one. For `processed.mkv` it means the output
is a **30 fps sampled** view of the filtered stream. That is the intent — it is a
visual reference to look at, and `raw.mkv` plus `data.csv` is the complete science record.
Sampling processed.mkv at 30 fps reduces compose/encode overhead by 95%, keeping the
GIL unconstrained so capture and raw.mkv achieve 565+ fps with zero frame drops.

**The gap is by design; its invisibility is not.** `filtered_full` counts
refusals, not non-arrivals, so the manifest cannot currently distinguish "the
feed was full" from "the frame never reached the feed". A live session shows all
three and they overshoot rather than reconcile:

    raw_pool 7030 + filtered_full 7749 + filtered_pool 1936 = 16715
    processed captured                                       6526

Treat that as three independent figures, not a sum. `pool_drops_*` are the live
pools, `*_full` are the recorder feeds.

## Cost of the two outputs

The raw feed is 0.82 MB of gray and measures ~0.34 ms per frame. The processed
feed is 2.45 MB of BGR plus a full overlay composition, measured by
`tools/overlay_prof.py` at **1.7–10.5 ms** depending on machine load, against a
2.30 ms frame budget at 434 fps. The spread is real — repeated runs on identical
input vary 6x on this box, so treat any single figure as indicative, not a
constant.

Composition is dominated by the ROI and the droplet contours. An earlier
full-frame `np.full_like` tint cost ~11 ms and has been replaced by
`_ov_blend_masked`, which limits the blend to the mask's bounding box and clips
through `cv2.fillPoly`; the profiler still prints the old figure, labelled
`reference only`.

The asymmetry is the reason the savers have separate threads, and it is why
`processed.mkv` is allowed to be sparse while `raw.mkv` is not. No weighting of
time slices fixes a gap that large.

The CSV ordering invariant that the old shared round-robin provided by luck is
now explicit: the raw thread publishes `state.rec_csv_max_frame` after each CSV
row, and the processed thread waits for it before encoding, so `processed.mkv`
can never cite a source frame `data.csv` has not recorded.

## The ring, not the disk

Each saver buffers through a bounded **in-RAM ring** (512 frames) and pipes
straight to ffmpeg's stdin. It was a disk spool until measured otherwise: every
frame was written to the NVMe and read back, and at 434 fps that round-trip
alone needs 0.69 GB/s for raw and 2.77 GB/s for both feeds against a measured
0.69 GB/s sustained write. The ring's job is jitter absorption — surviving an
encoder hiccup without stalling the capture thread — and both encoders drain
faster than the camera fills them, so a few hundred frames is ample. Measured
`peak_depth` in a live session: **4 frames**.

`spool_backend: "disk"` remains selectable for comparison.

## Filter pipeline

`app/filters.py` holds an ordered list. `apply()` runs enabled filters in order.
Each declares a `scope`: `global` (default, whole frame) or `roi` (histogram ROI
only, written back only there). `global` is the default so drawing an ROI can
never silently change what a filter does elsewhere. `set()` validates scope
rather than trusting it. See [FILTERS.md](FILTERS.md).

## Hardware

Optional dependencies (`pypylon`, `Fluigent`, `pyserial`) are imported
defensively. Missing hardware reports `unavailable` in the header and the rest of
the app keeps working.

