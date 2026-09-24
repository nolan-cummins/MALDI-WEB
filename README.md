# MALDI-WEB

FastAPI + vanilla JS port of the Qt-based MALDI controller (Basler camera,
Fluigent pumps, Arduino XYZ stage, JSON scripts, channel trackers, recording).
The original Qt app lives in `../MALDI` (read-only reference).

## Run

```bash
cd MALDI-WEB
PYTHONUNBUFFERED=1 python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8765
```

Open http://localhost:8765. With no `pypylon` / `Fluigent` / `pyserial`
installed the app runs in **SIM** mode (badge in header): simulated camera,
pumps and stage.

## UI layout (Qt parity)

- **Control** tab: camera stream on the left (FPS / REC / elapsed overlay);
  right column top: Camera Controls (exposure, gain, width, height — slider +
  value + Apply), Pumps (per-channel setpoint slider/spinbox, live pressure,
  zero), Recording (save location, target FPS, Record/Stop/Screenshot);
  right bottom: Stage Controls (per axis: live position, MoveTo, ±step,
  step/speed/accel apply, Zero).
- **Scripts** (JSON IDE), **Filters** (pipeline), **Trackers** (gates + edge
  actions), **Config** (raw config.json) tabs.

## API

REST + WebSocket (`/ws`), MJPEG at `/stream.mjpeg`. State at `/api/state`.
See `app/main.py` for the full route list; everything doable in the UI is
also doable via REST.

## Tests

```bash
python3 tools/smoke_test.py [base_url]   # headless checks against a running sim server
python3 tools/gen_test_clip.py           # regenerate assets/test_clip.avi
```
