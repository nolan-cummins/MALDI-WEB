# Installing MALDI-WEB on a new machine

## 1. Install uv (the only tool you need)
- **Windows:** `powershell -c "irm https://astral.sh/uv/install.ps1 | iex"`
- **Linux/macOS:** `curl -LsSf https://astral.sh/uv/install.sh | sh`

uv manages its own Python — no separate Python install needed.

## 2. Get the code
```bash
git clone <repo-url> MALDI-WEB
cd MALDI-WEB
```

## 3. Set up the environment and run
```bash
uv sync                      # creates .venv + installs everything from uv.lock
uv run uvicorn app.main:app --host 0.0.0.0 --port 8765
```
Open http://localhost:8765

**Note for cloud-synced / network folders** (rclone, Google Drive, Dropbox...):
venvs need real symlinks, which those mounts don't support. Put the venv on
local disk instead:
```bash
UV_PROJECT_ENVIRONMENT=~/.venvs/maldi-web uv sync
UV_PROJECT_ENVIRONMENT=~/.venvs/maldi-web uv run uvicorn app.main:app
```

## 4. Basler camera (pypylon)
`pypylon` is installed automatically by `uv sync` (self-contained wheel — no
pylon SDK needed just to import). To actually grab from a Basler camera you
still need the **pylon Camera Software Suite** (drivers/runtime) from
baslerweb.com installed on the machine. Without it the app runs fine on
video/sim sources and reports the camera as unavailable.

## 5. FFmpeg (video recording)
Download a Windows build from gyan.dev or BtbN (ffmpeg.org → download → "ffmpeg-release-essentials"), unzip, and either:
- add its `bin` folder to PATH, **or**
- place `ffmpeg.exe` next to the app.

Verify: `ffmpeg -version`. Recording falls back gracefully without it, but you want it.
(NVENC compression additionally needs an NVIDIA GPU; without one it auto-falls back to software x264.)

## 6. Fluigent pumps (SDK — bundled, no install)
The Fluigent SDK is **bundled with the app** at `tools/Fluigent/` — this is a
Python-3–fixed copy of the SDK 23.0.0 (the upstream/PyPI package is Python 2
and does **not** work; never `pip install` a Fluigent package). The app loads
it automatically; it includes native libraries for Windows/macOS/Linux.

Only the **Fluigent hardware driver / line manager** (from Fluigent's
Software Suite installer) needs to be on the machine for pumps to connect.
The app runs without hardware and reports `unavailable` for absent pump/stage devices. Manual commands still update desired pump setpoints locally, so script timing can be tested safely.
Verify: `python -c "import Fluigent.SDK as S; print(S.__version__)"` → 23.0.0


The app uses the bundled SDK automatically; pumps show `connected` when hardware is detected, otherwise `unavailable`.

## 7. Arduino stage
`pyserial` (installed by `uv sync`) is all that's needed. Plug the Arduino in, and the app auto-detects COM ports matching Arduino/CH340/CP210/FTDI at 115200 baud.

## 8. Run
```bash
uv run uvicorn app.main:app --host 0.0.0.0 --port 8765
```
Open http://localhost:8765. For other machines on the LAN use the host PC's IP.

**Auto-start (optional)**: create `start.bat`:
```bat
@echo off
cd /d C:\path\to\MALDI-WEB
uv run uvicorn app.main:app --host 0.0.0.0 --port 8765
pause
```

## Troubleshooting
| Symptom | Fix |
|---|---|
| `pypylon not installed` banner | run `uv sync`; the self-contained pypylon wheel should import |
| pumps `unavailable` | Fluigent hardware/driver absent; desired setpoints still work locally |
| stage `unavailable` | no matching Arduino/CH340/CP210/FTDI port; check Device Manager |
| recording fails | ffmpeg not on PATH |
| firewall prompt | allow Python on private networks |
