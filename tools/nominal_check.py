"""Does `fps_nominal` track a live height change, or is it frozen at Open time?

`ResultingFrameRate` is a function of height and exposure, not a constant. It was
read in exactly one place -- the Open path -- so `/api/state` kept reporting the
rate from camera start after any slider change, and the UI's "measured / ceiling"
readout showed a measured rate ABOVE its own ceiling. That is also why changing a
slider looked like it needed a camera refresh to take effect.

Reconfiguring the sensor is slow and blocks, so this runs it in the background
rather than inline: the check takes ~25 s and would otherwise time out.

Run against a server already using the camera:
    .venv\\Scripts\\python.exe tools\\nominal_check.py
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
BASE = "http://localhost:8765"


def post(path, payload, timeout=120):
    req = urllib.request.Request(BASE + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode())


def state():
    with urllib.request.urlopen(BASE + "/api/state", timeout=10) as r:
        return json.loads(r.read().decode())


def main():
    failures = 0
    for h in (940, 442, 1216):
        post("/api/camera/settings", {"height": h})
        time.sleep(7)          # let the capture thread drain the geometry queue
        s = state()
        nominal, measured = s.get("fps_nominal"), s.get("fps_measured")
        ok = abs(nominal - measured) / max(measured, 1) < 0.10
        failures += not ok
        print(f"height={h:<5} nominal={nominal:<8} measured={measured:<8} "
              f"{'ok' if ok else 'STALE -- nominal did not follow'}")

    print()
    if failures:
        print(f"FAILED: {failures} of 3 height changes left fps_nominal stale")
        return 1
    print("fps_nominal tracks the live sensor rate at every height")
    return 0


if __name__ == "__main__":
    sys.exit(main())
