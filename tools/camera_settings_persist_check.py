#!/usr/bin/env python3
"""Camera settings survive a bit-depth change, and gain/exposure are unit-safe.

The bug this guards against: only `bit_depth` was ever written to config.json,
so a depth change re-created the camera from `cfg.get("exposure", 100)` /
`cfg.get("gain", 0)` and silently reset the operator's settings. At gain 0 that
is a black stream, which is what made a depth switch look like a dead sensor.

Needs a running app:  python -m uvicorn app.main:app --port 8765
Exits 0 when it cannot reach one, so it is safe to wire into a suite.
"""
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8765"
CONFIG = Path(__file__).resolve().parent.parent / "config.json"

failures = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok: {name}")
    else:
        failures.append(name)
        print(f"FAIL: {name} {detail}")


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(f"{BASE}{path}", data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def wait_streaming(timeout=25.0):
    """The restart returns before the camera is back; poll for it."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            _, info = req("GET", "/api/camera/info")
            if info.get("device") == "streaming":
                return info
        except Exception:
            pass
        time.sleep(0.25)
    return None


def main():
    try:
        req("GET", "/api/camera/info")
    except Exception as e:
        print(f"SKIP: no app at {BASE} ({e}). Start it with "
              f"`python -m uvicorn app.main:app --port 8765` first.")
        return 0

    _, info0 = req("GET", "/api/camera/info")
    check("info reports exposure in ms, not us",
          info0.get("exposure", 1000) < 1000,
          f"exposure={info0.get('exposure')} looks like us, not ms")
    check("info reports gain as a 0-100 percent",
          0 <= info0.get("gain", -1) <= 100, f"gain={info0.get('gain')}")
    check("info carries the device exposure range",
          info0.get("exposure_min") is not None and info0.get("exposure_max", 0) > info0.get("exposure_min", 0),
          f"{info0.get('exposure_min')}-{info0.get('exposure_max')}")

    # ── gain is rejected outside 0-100, not clamped ──────────────────
    for bad in (-1, 101, 1000):
        s, b = req("POST", "/api/camera/settings", {"gain": bad})
        check(f"gain={bad} is rejected with 400", s == 400, f"got {s} {b}")
    s, _ = req("POST", "/api/camera/settings", {"gain": "abc"})
    check("a non-numeric gain is rejected with 400", s == 400, f"got {s}")

    # ── set a known gain/exposure, then flip the depth ───────────────
    # Tolerance is one hardware step, not zero. This Basler exposes ~36 distinct
    # gain values across its 0-48 range (measured: a 0-100 sweep collapses onto
    # 36 applied values), so one percent is worth ~2.8% and adjacent percents
    # land on the same setting. The percent is a request; the number reported
    # back is the one the device actually applied, and the point of these
    # checks is that it is the SAME after a restart, not that it equals the
    # request.
    STEP_PCT = 3.0
    req("POST", "/api/camera/settings", {"gain": 40.0, "exposure": 12.5})
    _, before = req("GET", "/api/camera/info")
    check("gain applied", abs(before.get("gain", 0) - 40.0) <= STEP_PCT,
          f"asked 40%, got {before.get('gain')}% (one step = {STEP_PCT}%)")
    check("exposure applied in ms", abs(before.get("exposure", 0) - 12.5) < 0.01,
          f"asked 12.5ms, got {before.get('exposure')}")

    cfg = json.loads(CONFIG.read_text()).get("camera", {})
    check("config persists the applied gain", "gain" in cfg, f"camera keys={list(cfg)}")
    check("config persists the applied exposure", "exposure" in cfg, f"camera keys={list(cfg)}")

    # The depth change restarts the camera. Both settings must come back.
    _, r = req("POST", "/api/camera/settings", {"bit_depth": 12})
    check("depth change reports a restart", r.get("restarted") is True, str(r))
    wait_streaming()
    _, after = req("GET", "/api/camera/info")
    check("gain survives 8 -> 12 bit", abs(after.get("gain", 0) - before.get("gain", 0)) <= 0.1,
          f"{before.get('gain')}% -> {after.get('gain')}%")
    check("exposure survives 8 -> 12 bit",
          abs(after.get("exposure", 0) - before.get("exposure", 0)) < 0.01,
          f"{before.get('exposure')}ms -> {after.get('exposure')}ms")

    req("POST", "/api/camera/settings", {"bit_depth": 8})
    wait_streaming()
    _, back = req("GET", "/api/camera/info")
    check("gain survives 12 -> 8 bit", abs(back.get("gain", 0) - before.get("gain", 0)) <= 0.1,
          f"{before.get('gain')}% -> {back.get('gain')}%")
    check("exposure survives 12 -> 8 bit",
          abs(back.get("exposure", 0) - before.get("exposure", 0)) < 0.01,
          f"{before.get('exposure')}ms -> {back.get('exposure')}ms")

    print(f"\n{'FAILED: ' + ', '.join(failures) if failures else 'camera settings persist checks passed'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
