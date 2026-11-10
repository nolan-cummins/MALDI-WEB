# Recording

Two outputs, deliberately not equal.

| | `raw.mkv` | `processed.mkv` |
|---|---|---|
| What | **the science copy** | a derived operator view |
| Content | gray, unfiltered, lossless | BGR, filtered, overlays burned in |
| Codec | `ffv1` or `libx264 -qp 0` | usually `hevc_nvenc` (lossy) |
| Fed from | the capture thread | the filter thread |
| At 434 fps | **complete, 0 refused** | **sampled — by design** |

`processed.mkv` exists to be looked at, so it is fed from the filter thread and
inherits that thread's single-slot drop-oldest pool. When the filter thread falls
behind, frames are dropped before they reach the filtered feed at all. That is the
intended behaviour, not a defect: `raw.mkv` plus `data.csv` is the record, and
every frame `processed.mkv` skipped is still in both. See
[ARCHITECTURE.md](ARCHITECTURE.md) for why the two feeds are fed from different
threads.

**Where it goes.** The Recording pane's **Folder** field is where the session
folder is created (`FOLDER/NAME_timestamp/`). Leave it blank for the app's own
`recordings/`; otherwise type a path or press the folder button for the server's
folder dialog (it opens on the machine running the server). The path can be
absolute or relative to the app folder, and a folder that does not exist yet is
created. A path that is a file, or that cannot be created or written to, is
refused at Record with the reason, before anything starts. The choice is
remembered in the browser. The request field is `output_dir`; `save_location` is
still only the folder-name stem. Loading a recording back for test playback is
still limited to `recordings/`.

**Units.** Everything recorded is in px: `data.csv`'s tracker columns
(`speed_px_s`, `width_px`) and the videos. To convert, `manifest.json` stores
`magnification` and `um_per_px` as they were at record start (the camera pane's
objective cannot be changed during a recording; `um_per_px` is `null` for an
uncalibrated one), and `trackers`, every tracker as configured then: its gates
(an array's channel width is their length), threshold, and for an array its
`depth_um`, the channel depth needed to turn velocity into a flow rate. The
`record_start` line in `data.events.jsonl` repeats the magnification and um/px.

**Reading the manifest.** `feeds_refused` counts frames the feed *refused*. It
does not count frames that never reached the feed, because they were already
dropped upstream by a live pool. The three counters are independent and do not
sum to `csv_rows`; treat them as three separate figures, not a reconciliation.

**When the chosen encoder cannot run.** NVENC's options differ between ffmpeg
builds (older ones accept only `-spatial-aq`, not `-spatial_aq`, and predate
the `p1`..`p7` presets, `-tune` and `-multipass`). The NVENC arguments are
built from what `ffmpeg -h encoder=<name>` lists, so an option the build lacks
is left at its default instead of rejected. Before a session starts, the exact
`processed.mkv` command line runs a two-frame test encode (cached per binary
and settings). If that fails, or the encoder still dies at start,
`processed.mkv` switches to libx264. `raw.mkv` is never stopped because of the
processed encoder. The swap is logged once and recorded in the manifest as
`encoder_fallback` with the reason.

**The overlay matches the live view.** `processed.mkv`'s overlay is drawn by
`app/overlay.py` as a line-for-line transcription of the canvas's
`redrawCanvas` (app.js). The canvas sizes everything in CSS pixels of the view
(12 px text, 2 px lines, `[6, 4]` dashes), so at record start the browser sends
`overlay_scale`, the frame pixels per CSS pixel of the fitted view. The
recording then draws everything at the size it has on screen. Without it, a
1560 px wide view is assumed. The manifest records the value used. Labels use the
browser's own monospace font, pre-rendered into `app/assets/overlay_font.png`
by `tools/build_overlay_font.py`.

## What each file is

| File | Contents |
|---|---|
| `raw.mkv` | The science copy. Lossless, every captured frame. |
| `processed.mkv` | Operator visual reference, sampled at 30 fps with ROI, gates, and droplet contours drawn in at high quality (HEVC NVENC p4/cq 15 or x264 medium/crf 16). |
| `data.csv` | Per-frame telemetry at **capture** rate: timestamp and `perf_counter_ns` (both the moment the frame was grabbed, not when its row was written), `source_frame`, pumps, stage XYZ, every filter's state, every tracker's fields. |
| `raw.frames.csv` | `video_frame, source_frame` — the join key from `raw.mkv` to `data.csv`. |
| `processed.frames.csv` | Same for `processed.mkv`. |
| `manifest.json` | Geometry, fps, `magnification` and `um_per_px` (the camera panel's objective at record start; `null` if uncalibrated), per-output encoder/pix_fmt/lossless/dropped, `csv_rows`, **`feeds_refused`**, `no_frames_dropped`, and what was *requested* vs *used*. |
| `data.events.jsonl` | Append-only session log: `record_start`, `recording_stop`. Survives restarts. |
| `*.mkv.log` | ffmpeg's stderr. |

## The contract

- **`raw.mkv` is lossless, and the manifest says which codec made it.** Both
  options are verified byte-for-byte in `tools/codec_bench.py` — it decodes the
  output and compares every byte against the source. `lossless: true` is never
  taken on trust from the encoder settings.
- **No frame on the raw path is ever dropped silently.** A frame refused at the
  feed bound, or at the ring's bound, is counted, and the count reaches
  `/api/state` while recording and `manifest.json` afterwards. `raw.mkv` is fed
  from the capture thread, so "captured but not recorded" cannot happen to it.
- **`no_frames_dropped` means it.** It includes the *feed* refusals, not just
  spool losses. This was the bug that let a session refuse 14257 of 19243 frames
  and still report `true`.
- **`processed.mkv` is sampled, and `no_frames_dropped` will be `false` when it
  is.** That flag is the AND of the two outputs, so a sparse processed view
  makes it false even on a session where `raw.mkv` is complete. Check the
  per-output `captured` / `dropped` rather than the global flag.
- **`source_frame` is the only join key.** Every producer stamps it at the grab,
  so a sparse `processed.mkv` is still fully traceable to complete raw data.
  `raw.frames.csv` is strictly increasing. `processed.frames.csv` is too, unless
  a recorder thread outlives its join at Stop — `stop_recording_thread` then
  skips its settle pass rather than putting two consumers on one queue.

## Request options

`POST /api/record/start`:

| Field | Default | Notes |
|---|---|---|
| `fps` | 30 | The **container's declared playback rate only.** There is no rate governor — every captured frame is encoded, and real timing is recovered from `data.csv`. |
| `raw_codec` | `ffv1` | `ffv1` or `libx264_lossless`. Both lossless; measured 452–487 fps vs 694 fps on real camera data under load. |
| `spool_backend` | `ram` | `ram` or `disk`. The ring is the default; disk is kept for comparison. |
| `bit_depth` | 8 | `source` follows the camera. |

The processed encoder is chosen in the UI and does **not** affect `raw.mkv`, which
is always pinned lossless.

## Diagnostics

- `GET /api/record/debug` — live per-output state: spool depth, whether the
  feeder thread is alive, the ffmpeg pid. A stalled output is otherwise
  indistinguishable from a slow one.
- `GET /api/timings` → `Recording` group — `raw_spool` and `proc_spool` in ms.
  Compare against the frame budget in `Total/frame_total`.
- `tools/verify_session.py <dir>` — offline: manifest, CSV contiguity, sidecar
  joins, and a decoded round-trip of `raw.mkv`.
- `tools/codec_bench.py` — which lossless codec sustains a given rate, verified
  bit-exact, on real captured frames.
