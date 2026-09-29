# Architecture

## Frame path

```
camera / video source  (app/camera.py, app/video.py)
        │
        ├─► state.set_raw_frame()      ── unfiltered, for trackers
        │        │
        │        └─► trackers.process() ── gates, arrays, droplet detection
        │
        └─► filters.FilterPipeline.apply()
                 │
                 ├─► display  (MJPEG /stream.mjpeg, WebSocket /ws)
                 └─► datalogger.on_frame()  (only while recording)
```

`app/state.py` owns the frame. Raw is published before the filter chain runs, so
trackers always sample the unfiltered scene regardless of what the display
pipeline is doing.

## Filter pipeline

`app/filters.py` holds an ordered list of filters. `apply()` runs enabled
filters in order and returns the result. Each filter declares a `scope`:

- `global` (default) — runs on the whole frame
- `roi` — runs only inside the histogram ROI, and the result is written back
  only there

`global` is the default so that drawing an ROI can never silently change what a
filter does to the rest of the image. `set()` validates scope rather than
trusting it. See [FILTERS.md](FILTERS.md).

## Display vs recording

The display overlay is recording-only. Recording composites the ROI overlay in
`app/main.py`; live viewing does not, so the feedback loop stays cheap. The
datalogger (`app/datalogger.py`) writes on its own thread, so a slow disk
doesn't stall the frame path.

## Frame consumers

`app/state.py` ref-counts display and recording consumers. The encoder is
configured and validated through `app/video.py`'s `default_encoder_settings()`,
`_validate()` and `build_command()` rather than hardcoded.

## Hardware

Optional dependencies (`pypylon`, `Fluigent`, `pyserial`) are imported
defensively. Missing hardware reports `unavailable` in the header and the rest
of the app continues to work.
