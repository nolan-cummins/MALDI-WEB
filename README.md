# MALDI-WEB
<img width="2553" height="1228" alt="image" src="https://github.com/user-attachments/assets/ed1a44e5-09e5-444e-bb8a-3de8c0994221" />

FastAPI + vanilla JS MALDI controller: Basler camera,
Fluigent pumps, Arduino XYZ stage, JSON scripts, channel trackers, recording.

## Install

See [INSTALL.md](INSTALL.md) for the full walkthrough, including the
network-folder venv caveat.

```bash
uv sync
uv run maldi-web
```

Open <http://localhost:8765>. Hardware that isn't installed reports itself as
`unavailable` in the header and the rest of the app keeps working.

## After editing code

| Changed | Do this |
| --- | --- |
| `app/**.py` | **Restart the server.** Python imports the module once at startup. |
| `static/**.js`, `static/**.css`, `static/**.html` | Reload the browser. Static files are read per request. |

A browser reload cannot pick up a Python change. If backend edits appear to do
nothing, the server is the reason, not your code.

## Usage

- **Control** — camera stream with FPS/REC overlay, plus camera, pumps, stage
  and recording panels. The camera panel's **Magnification** (20x, 10x, 4x)
  selects the objective; the pencil edits that objective's µm/px. Both are
  system settings, saved under `optics` in the root `config.json`, and each
  recording's `manifest.json` records the `magnification` and `um_per_px` in
  effect (`null` for an uncalibrated objective).
- **Scripts** — JSON script IDE and a run/stop list.
- **Console** — command console and the mini console (button, lower right). See
  [docs/CONSOLE.md](docs/CONSOLE.md).
- **Filters** — the filter pipeline, applied in order to the stream. See
  [docs/FILTERS.md](docs/FILTERS.md).
- **Trackers** — line gates and channel arrays, with wall detection, droplet
  sizing and speed. See [docs/TRACKERS.md](docs/TRACKERS.md).
- **Recording** — a lossless `raw.mkv` science copy plus a `processed.mkv`
  operator view, with per-frame telemetry in `data.csv`. See
  [docs/RECORDING.md](docs/RECORDING.md).
- **One-Offs** — hard-coded programs with their own UI, such as the LHS
  spontaneous-droplet characterization. See [docs/ONEOFFS.md](docs/ONEOFFS.md).

## API

REST + WebSocket (`/ws`), MJPEG at `/stream.mjpeg`, state at `/api/state`.
See `app/main.py` for the route list; everything doable in the UI is also
doable via REST.

## Documentation

| Document | Covers |
| --- | --- |
| [INSTALL.md](INSTALL.md) | Setup, dependencies, running |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Threads, frame path, queue design |
| [docs/RECORDING.md](docs/RECORDING.md) | The two outputs, the losslessness contract, session files |
| [docs/FILTERS.md](docs/FILTERS.md) | Filter registry, scope, adding a filter |
| [docs/TRACKERS.md](docs/TRACKERS.md) | Gates, arrays, wall fitting, droplets |
| [docs/CONSOLE.md](docs/CONSOLE.md) | Command language, mini console, warp |
| [docs/ONEOFFS.md](docs/ONEOFFS.md) | One-off programs: Spontaneous Characterization, On-Demand Deposition, Array-wise (hybrid) |
| [docs/TESTING.md](docs/TESTING.md) | Running the check suites |
| [docs/VENDORING.md](docs/VENDORING.md) | Vendored third-party code |
| [firmware/README.md](firmware/README.md) | Stage Arduino sketch, telemetry rate, uploading |

## Tests

```bash
python3 tools/smoke_test.py [base_url]   # headless checks against a running server
python3 tools/gen_test_clip.py           # regenerate assets/test_clip.avi
```

The `tools/phase*.py` suites cover individual features; each takes an optional
base URL. See [docs/TESTING.md](docs/TESTING.md).
