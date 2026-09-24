# Installing MALDI-WEB on a new machine (Windows example)

## 1. Python
Install **Python 3.11+** from python.org. During setup check **"Add Python to PATH"**.

```powershell
python --version
```

## 2. Get the code
Copy the `MALDI-WEB` folder to the machine (or `git clone` your repo), open a terminal in it:

```powershell
cd C:\path\to\MALDI-WEB
python -m venv .venv
.\.venv\Scripts\activate
pip install fastapi "uvicorn[standard]" opencv-python numpy pyserial
```

## 3. FFmpeg (video recording)
Download a Windows build from gyan.dev or BtbN (ffmpeg.org → download → "ffmpeg-release-essentials"), unzip, and either:
- add its `bin` folder to PATH, **or**
- place `ffmpeg.exe` next to the app.

Verify: `ffmpeg -version`. Recording falls back gracefully without it, but you want it.
(NVENC compression additionally needs an NVIDIA GPU; without one it auto-falls back to software x264.)

## 4. Basler camera (pypylon)
1. Install the **Basler pylon Camera Software Suite** (Windows) from baslerweb.com — this installs the drivers and runtime.
2. In the same pylon installer (or afterwards) install the **python bindings** / or:
```powershell
pip install pypylon
```
3. Verify: `python -c "import pypylon; print('ok')"` and open **ppyln Viewer** once to confirm the camera works.

Without pylon the app still runs (sim mode + honest `fallback` statuses).

## 5. Fluigent pumps (SDK — bundled, no install)
The Fluigent SDK is **bundled with the app** at `tools/Fluigent/` — this is a
Python-3–fixed copy of the SDK 23.0.0 (the upstream/PyPI package is Python 2
and does **not** work; never `pip install` a Fluigent package). The app loads
it automatically; it includes native libraries for Windows/macOS/Linux.

Only the **Fluigent hardware driver / line manager** (from Fluigent's
Software Suite installer) needs to be on the machine for pumps to connect.
If the driver is absent the app reports `fallback-sim` for pumps.

Verify: `python -c "import Fluigent.SDK as S; print(S.__version__)"` → 23.0.0


The app already uses it (guarded import) — when present, pumps show `connected`; otherwise `fallback-sim`.

## 6. Arduino stage
`pyserial` (installed above) is all that's needed. Plug the Arduino in, and the app auto-detects COM ports matching Arduino/CH340/CP210/FTDI at 115200 baud.

## 7. Run
```powershell
cd C:\path\to\MALDI-WEB
.\.venv\Scripts\activate
python -m uvicorn app.main:app --host 0.0.0.0 --port 8765
```
Open http://localhost:8765. For other machines on the LAN use the host PC's IP.

**Auto-start (optional)**: create `start.bat`:
```bat
@echo off
cd /d C:\path\to\MALDI-WEB
call .venv\Scripts\activate
python -m uvicorn app.main:app --host 0.0.0.0 --port 8765
pause
```

## Troubleshooting
| Symptom | Fix |
|---|---|
| `pypylon not installed` banner | pylon suite/pip pypylon missing, or camera used by pylon Viewer |
| pumps `fallback-sim` | Fluigent SDK not installed / line not powered |
| stage `fallback-sim` | no COM port matching Arduino VID/PID; check Device Manager driver |
| recording fails | ffmpeg not on PATH |
| firewall prompt | allow Python on private networks |
