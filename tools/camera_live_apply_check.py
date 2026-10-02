#!/usr/bin/env python3
"""Guards for the exposure ceiling and live camera-apply (Phase 4).

Two regressions these lock in:

1. Exposure ceiling. The Basler reports a 10 s maximum, so the slider offered a
   range four orders of magnitude wider than this instrument can use: at 30 fps
   the frame period is 33.3 ms and anything longer smears motion. The ceiling is
   asserted in the SOURCE (it is a policy, not a runtime observation, so it must
   hold even with no camera attached) and in the markup.

2. Live apply. Exposure/gain/width/height used to need an Apply button, so the
   displayed value and the sensor disagreed until the operator noticed. The
   button is gone; what must NOT come back is an unthrottled write per `input`
   event, or a drag queues hundreds of camera reconfigures.

Source-level by design: runs with no camera, and the behaviour itself is covered
against real hardware by logs/p4_camera_check.py.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8", errors="replace")


CAMERA = read("app/camera.py")
MAIN = read("app/main.py")
APPJS = read("static/app.js")
HTML = read("static/index.html")
DATALOG = read("app/datalogger.py")

VIDEO = read("app/video.py")

failures = []


def check(label, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  [{detail}]" if detail else ""))
    if not cond:
        failures.append(label)


# ── 1. exposure ceiling ────────────────────────────────────────────────
check("camera.py defines the application ceiling",
      re.search(r"EXPOSURE_MAX_MS\s*=\s*33(\.0)?\b", CAMERA) is not None)
check("the ceiling is applied to the DEVICE-reported range",
      re.search(r"expo_max_us\s*=\s*min\(expo_hi,\s*EXPOSURE_MAX_MS", CAMERA)
      is not None,
      "min() so a stricter camera is never widened")
check("the pre-open fallback is capped too",
      re.search(r"expo_max_us\s*=\s*EXPOSURE_MAX_MS\s*\*\s*1000", CAMERA) is not None,
      "before _poll_ranges there is no device to ask")
check("/api/camera/info also caps, not just the camera thread",
      "EXPOSURE_MAX_MS" in MAIN)
check("the HTML fallback no longer offers 10000 ms",
      "max=\"10000\"" not in HTML)
check("the HTML fallback max matches the ceiling",
      re.search(r'id="cam-bitdepth"', HTML) is not None
      and 'max="33"' in HTML)

# ── 2. live apply ──────────────────────────────────────────────────────
check("the Apply buttons are gone from the four live rows",
      "cam-apply" not in HTML and "cam-apply" not in APPJS)
check("bit depth KEEPS its Apply (pixel format needs a reopen)",
      'id="btn-bd-apply"' in HTML)
check("the slider applies on input (live), not on a click",
      re.search(r'slider\.addEventListener\("input"', APPJS) is not None)
check("writes are debounced, so a drag cannot flood the camera",
      "CAM_LIVE_APPLY_MS" in APPJS and "clearTimeout(camTimers[setting])" in APPJS)
check("the pending timer is replaced, not stacked",
      re.search(r"camTimers\[setting\]\s*=\s*setTimeout", APPJS) is not None)
check("a typed value flushes immediately on change",
      re.search(r'num\.addEventListener\("change"', APPJS) is not None)
check("reconciliation skips the control being dragged",
      "loadCameraInfo({ skip: setting })" in APPJS and "s !== skip" in APPJS,
      "otherwise the poll fights the thumb and the slider snaps back")
check("/api/camera/info reports width/height to reconcile against",
      '"width":' in MAIN and '"height":' in MAIN)

# ── 2b. geometry applies live, via a stop/write/restart ───────────────
# Width/Height are not writable while grabbing (pylon: "Node is not writable",
# measured in logs/_probe.py). The app used to attempt the inline write anyway,
# swallow the refusal, and the control looked inert until something restarted the
# camera. The proven fix is the Qt one this app was ported from
# (MALDI/camera.py:384-429): stop the stream, write, restart.
check("geometry is written behind a stop/write/restart",
      "def _reconfigure" in CAMERA and "StopGrabbing" in CAMERA
      and "GrabStrategy_LatestImageOnly" in CAMERA,
      "without this, Width.SetValue raises AccessException while grabbing")
check("geometry is queued for the capture thread, not written from the handler",
      "def _drain_pending" in CAMERA and "_drain_pending()" in CAMERA
      and "self._queue_geometry(" in CAMERA,
      "StopGrabbing from the API thread pulls the camera out from under "
      "the capture thread's RetrieveResult")
check("the Inc grid is honoured when writing a node",
      "inc = node.Inc" in CAMERA and "// inc) * inc" in CAMERA,
      "Width steps by Inc=4 here, so 1281 is OutOfRange unless floored")
# getattr(node, "Inc", 0) is NOT sufficient: float nodes have no increment and
# pylon raises RuntimeException from the getter (not AttributeError, which is
# all getattr's default handles). That aborted _set before SetValue ran and
# left gain pinned at 0 -- caught by the live check, locked here.
check("reading Inc is guarded so a float node cannot abort the write",
      re.search(r"try:\s*\n\s*inc = node\.Inc\s*\n\s*except Exception:", CAMERA)
      is not None,
      "an unguarded Inc read silently skips Gain/ExposureTime writes")
check("the endpoint waits for the applied value before persisting it",
      "wait_for_geometry" in MAIN and "wait_for_geometry" in CAMERA,
      "otherwise the config stores the request, not what the sensor granted")

# ── 3. the stop event records how the session ended ────────────────────
check("datalogger.close accepts a summary",
      re.search(r"def close\(self, summary", DATALOG) is not None)
check("the summary is merged into the stop event",
      "recording_stop" in DATALOG and "ev[k] = v" in DATALOG)
check("stop passes frames/rows/ok/failures/reason",
      re.search(r'_datalogger\.close\(\{', MAIN) is not None
      and '"reason": "error" if failures else "stop"' in MAIN)
check("failures is computed BEFORE the datalogger closes",
      MAIN.index("failures = {name: st.get")
      < MAIN.index("_datalogger.close("),
      "the summary is what distinguishes an error ending from a clean stop")

# ── 3b. the error path actually runs ────────────────────────────────
# `_explain_exit` is a METHOD (video.py:438) but the feeder called it as a bare
# function. The resulting NameError killed the feeder thread on exactly the one
# path that exists to report a dead encoder -- so self.error was never set, the
# stop event said ok:true, and a session that lost its video claimed success.
# It stayed invisible because nothing ever forced ffmpeg to die.
check("_explain_exit is a method", "def _explain_exit(self, rc)" in VIDEO)
# Call sites only -- the `def` line legitimately has no `self.`.
check("it is CALLED as a method, not as a bare function",
      re.search(r"\{_explain_exit\(rc\)", VIDEO) is None,
      "a bare call raises NameError in the feeder and loses the error entirely")

print()
if failures:
    print(f"FAILED: {len(failures)} check(s) failed")
    sys.exit(1)
print("camera live-apply + exposure-ceiling checks passed")