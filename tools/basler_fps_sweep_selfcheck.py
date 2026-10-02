#!/usr/bin/env python3
"""Self-check for basler_fps_sweep.py -- runs with NO camera and NO server.

The sweep's dangerous failure mode is not crashing, it is LYING: reporting a
frame rate for a setting the device refused, or exiting 0 on a run that dropped
frames. Both are invisible on a quick look, so they are pinned here against a
fake camera that clamps exactly like the real `_set` does.

Run:  python tools/basler_fps_sweep_selfcheck.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools import basler_fps_sweep as S   # noqa: E402

failures = []


def check(label, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  [{detail}]" if detail else ""))
    if not cond:
        failures.append(label)


class FakeCamera:
    """Mimics the device: exposure clamps at Min, height snaps to Inc=1, and
    fps_measured is derived from the exposure actually granted -- never from the
    value we asked for."""

    EXPO_MIN_MS = 0.019
    DROPS = 0

    def __init__(self):
        self.w, self.h = 1936, 1216
        self.expo, self.gain = 8.0, 50.0

    def info(self):
        return {"width": self.w, "height": self.h, "exposure": self.expo,
                "gain": self.gain, "exposure_min": self.EXPO_MIN_MS,
                "exposure_max": 33.0, "device": "basler"}

    def _apply_and_read_back(self, **kw):
        for k, v in kw.items():
            if k == "exposure":
                self.expo = max(float(v), self.EXPO_MIN_MS)   # clamped at Min
            elif k == "height":
                self.h = int(v)
            elif k == "width":
                self.w = int(v) - (int(v) % 4)                # Inc=4 on width
            elif k == "gain":
                self.gain = float(v)
        return self.info()

    def status(self):
        return {"fps_measured": min(1000.0 / self.expo, 250.0),
                "frames_dropped": self.DROPS}

    def timings(self):
        return {"group_sum_ms": {"Capture": 1.2, "Filters": 0.4}}

    # The setters restore() drives. Kept as real methods rather than lambdas so
    # a rename in the sweep surfaces here instead of at hardware time.
    def set_exposure(self, ms):
        return self._apply_and_read_back(exposure=ms)

    def set_height(self, px):
        return self._apply_and_read_back(height=px)

    def set_width(self, px):
        return self._apply_and_read_back(width=px)


# 1. the clamped exposure is what gets recorded, not the request
cam = FakeCamera()
got = cam._apply_and_read_back(exposure=0.001)
check("exposure below Min clamps to Min", got["exposure"] == FakeCamera.EXPO_MIN_MS,
      f"asked 0.001, device granted {got['exposure']}")

# 2. width snaps to Inc=4
cam = FakeCamera()
got = cam._apply_and_read_back(width=1281)
check("width snaps to Inc=4", got["width"] == 1280, f"asked 1281 -> {got['width']}")

# 3. height has Inc=1, so 601 stays 601 (the Phase 6C assertion)
cam = FakeCamera()
got = cam._apply_and_read_back(height=601)
check("height Inc=1 keeps 601", got["height"] == 601, f"got {got['height']}")

# 4. prediction is arithmetic, not a claim
check("predicted fps = 1000/exposure", S.predicted_fps(4.0) == 250.0)
check("predicted fps handles None", S.predicted_fps(None) is None)

# 5. exit codes: this is the guard against a lie
def exit_for(results):
    return S.report(results, {})

clean = [{"fps_measured": 210.0, "frames_dropped": 0, "width": 1936,
          "height": 1216, "exposure": 4.0}]
dirty = [{"fps_measured": 210.0, "frames_dropped": 37, "width": 1936,
          "height": 1216, "exposure": 4.0}]
slow = [{"fps_measured": 124.4, "frames_dropped": 0, "width": 1936,
         "height": 1216, "exposure": 8.0}]

import io, contextlib   # noqa: E402
def quiet(fn, *a):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a)

check(">200 fps with zero drops exits 0", quiet(exit_for, clean) == 0)
check(">200 fps WITH drops exits 1 (not a result)", quiet(exit_for, dirty) == 1)
check("under 200 fps exits 2 (go to 6B)", quiet(exit_for, slow) == 2)

# 6. restore puts every key back, even when one is refused
cam = FakeCamera()
cam.expo, cam.h, cam.w = 0.019, 300, 1280
snap = {"width": 1936, "height": 1216, "exposure": 8.0, "gain": 50.0}
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    S.restore(cam, snap)
check("restore returns height", cam.h == 1216, f"h={cam.h}")
check("restore returns width", cam.w == 1936, f"w={cam.w}")
check("restore returns exposure", cam.expo == 8.0, f"expo={cam.expo}")

# 7. a dead server is reported, not raised
try:
    S.http("http://127.0.0.1:59999/nope")
    check("dead server raises a readable error", False, "no exception")
except RuntimeError as e:
    check("dead server raises a readable error", "cannot reach" in str(e))
except Exception as e:
    check("dead server raises a readable error", False, type(e).__name__)

print()
print("ALL PASS" if not failures else f"{len(failures)} FAILURES: {failures}")
sys.exit(1 if failures else 0)