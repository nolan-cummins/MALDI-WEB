# MALDI-WEB
<img width="2553" height="1228" alt="image" src="https://github.com/user-attachments/assets/ed1a44e5-09e5-444e-bb8a-3de8c0994221" />

FastAPI + vanilla JS MALDI controller: Basler camera, Fluigent pumps, Arduino
XYZ stage, JSON scripts with variables, channel trackers, lossless recording,
and one-off programs such as grid-wise deposition on a slide.

## Install

See [INSTALL.md](INSTALL.md) for the full walkthrough, including the
network-folder venv caveat.

```bash
uv sync
uv run maldi-web
```

Open <http://localhost:8765>. Hardware that isn't installed reports itself as
`unavailable` in the header and the rest of the app keeps working. Ctrl+C
stops the server, even with pages open.

To open it as <http://maldi-web.com> on this computer, run
`powershell -ExecutionPolicy Bypass -File tools\local_domain.ps1` once (it asks
for administrator rights; `-Port` if not 8765, `-Remove` to undo).

| Option | Use |
| --- | --- |
| `--port 8799` | Another port (default 8765) |
| `--host 127.0.0.1` | Listen locally only (default `0.0.0.0`) |
| `--no-hardware` | Leave the pumps and stage alone, for a second server beside a live one. The camera is still opened if it is free. |

## After editing code

| Changed | Do this |
| --- | --- |
| `app/**.py` | **Restart the server.** Python imports the module once at startup. |
| `static/**.js`, `static/**.css`, `static/**.html` | Reload the browser. Static files are read per request. |

A browser reload cannot pick up a Python change. If backend edits appear to do
nothing, the server is the reason, not your code.

## Usage

- **Control** — camera stream with FPS/REC overlay and device status chips,
  plus the panes below.
- **Camera** — exposure, gain, size. **Magnification** (40x, 20x, 10x, 4x) selects
  the objective; the pencil edits that objective's µm/px. Both are system
  settings, saved under `optics` in the root `config.json`, and each
  recording's `manifest.json` records the `magnification` and `um_per_px` in
  effect (`null` for an uncalibrated objective).
- **Pumps** — pressure per channel.
- **Stage** — X, Y, Z moves and jogs, in steps or µm (µm entries snap to whole
  steps). **µm / step** (default 0.62) is kept in `config.json`. The Arduino
  sketch is in [firmware/](firmware/README.md).
- **Scripts** — JSON script IDE and a run/stop list. A script can use
  variables (bare names, saved as `"$name"`); those are templates, filled in
  per cell by Array-wise. See [docs/CONSOLE.md](docs/CONSOLE.md).
- **Console** — command console and the mini console (button, lower right). See
  [docs/CONSOLE.md](docs/CONSOLE.md).
- **Filters** — the filter pipeline, applied in order to the stream. See
  [docs/FILTERS.md](docs/FILTERS.md).
- **Trackers** — line gates and channel arrays, with wall detection, droplet
  sizing and speed. See [docs/TRACKERS.md](docs/TRACKERS.md).
- **Recording** — a lossless `raw.mkv` science copy plus a `processed.mkv`
  operator view, with per-frame telemetry in `data.csv` (frame times are the
  camera grab times). Pump and stage readings go to `data_hardware.csv` at
  **HW poll (Hz)**, 100 by default. See [docs/RECORDING.md](docs/RECORDING.md).
- **One-Offs** — hard-coded programs with their own UI. See
  [docs/ONEOFFS.md](docs/ONEOFFS.md).
  - **Spontaneous Characterization** — the LHS spontaneous-droplet sweep.
  - **On-Demand Deposition** — manual deposition with per-drop results.
  - **Array-wise (hybrid)** — a grid of cells on the slide (stage X by Z; Y is
    the slide distance). Run a script in one cell, or across a selection with
    per-cell variable values, Y and waits. Each run can record one clip per
    cell, and every cell keeps a log of what was done there in
    `grid_data.json`. Alignment markers mark the grid's corners.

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
uv run maldi-web --no-hardware --port 8799                     # a server to test against
uv run python tools/smoke_test.py http://127.0.0.1:8799        # headless checks
uv run python tools/oneoffs_grid_check.py                      # Array-wise logic, no server
uv run python tools/oneoffs_grid_server_check.py http://127.0.0.1:8799
uv run python tools/gen_test_clip.py                           # regenerate assets/test_clip.avi
```

The `tools/phase*.py` suites cover individual features; each takes a base
URL. **Always pass one.** Most default to `http://127.0.0.1:8765`, which is
the live server and the real rig when one is running. See
[docs/TESTING.md](docs/TESTING.md).
