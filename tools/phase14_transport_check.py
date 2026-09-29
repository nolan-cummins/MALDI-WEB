#!/usr/bin/env python3
"""P14 rendered + behavioural check: video transport (speed + position).

The speed control is only real if the *frame rate actually changes*. Asserting
the API echoes the rate back is vacuous — a server that stores the value and
ignores it passes. So the primary assertion measures frames advanced per second
through /api/state at two different rates and requires the slower one to be
meaningfully slower.

The clip loops, so `frame` resets to 0 at the end. A negative delta is read as
one full lap rather than silently producing a nonsense negative rate.

Restores 1x and the original source on the way out.
"""
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
CLIP = "recordings/test.mkv"
_failed: list[str] = []


def check(name, cond, info=""):
    if cond:
        print(f"ok: {name}")
    else:
        print(f"FAIL: {name} {info}")
        _failed.append(name)


def req(path, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode()
    r = urllib.request.Request(BASE + path, method=method, data=data,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=10) as resp:
        return json.loads(resp.read().decode() or "{}")


def source():
    return req("/api/state").get("source", {})


def measure(seconds=3.0):
    """Frames per second actually being delivered, loop-aware."""
    a = source()
    total = a.get("total_frames") or 0
    t0 = time.time()
    time.sleep(seconds)
    b = source()
    dt = time.time() - t0
    delta = (b.get("frame") or 0) - (a.get("frame") or 0)
    if total and delta < 0:
        delta += total  # the clip wrapped once
    return delta / max(dt, 1e-6), b


def set_speed(rate):
    return req("/api/video/speed", "POST", {"rate": rate})


def main():
    print("-- unit: clamping")
    v = subprocess.run([sys.executable, "-c", """
import sys; sys.path.insert(0, '.')
from app.camera import VideoLoader
v = VideoLoader("x.mkv")
print("LOW", v.set_speed(0.001))
print("HIGH", v.set_speed(99.0))
try:
    v.set_speed("abc")
    print("ACCEPTED-BAD")
except ValueError as e:
    print("REJECTED", e)
print("FINAL", v.speed)
"""], capture_output=True, text=True, cwd=".")
    out = dict(line.split(" ", 1) for line in v.stdout.strip().splitlines() if " " in line)
    check("speed clamps to 0.1x", out.get("LOW") == "0.1", v.stdout)
    check("speed clamps to 8x", out.get("HIGH") == "8.0", v.stdout)
    # A traceback is not the assertion. The call must return normally, report the
    # rejection, and leave the previous rate untouched — a validator that raised
    # before touching the state would pass a looser check.
    check("non-numeric rate is rejected", "REJECTED" in out, v.stdout)
    check("a rejected rate leaves the old one in force", out.get("FINAL") == "8.0", v.stdout)

    print("-- endpoint validation")
    try:
        set_speed("abc")
        check("bad rate -> 400", False, "accepted a string")
    except urllib.error.HTTPError as e:
        check("bad rate -> 400", e.code == 400, str(e.code))

    print("-- load clip")
    req("/api/camera/start?filepath=" + CLIP, "POST")
    time.sleep(3)
    s = source()
    if s.get("type") != "video":
        print(f"FAILED: no video source ({s.get('type')}); cannot measure transport")
        sys.exit(1)
    check("video source active", True)
    check("speed resets to 1x on load", s.get("speed") == 1.0, str(s.get("speed")))

    print("-- behavioural: the rate really changes throughput")
    set_speed(1.0); time.sleep(1.0)
    fps_1x, _ = measure()
    set_speed(0.5); time.sleep(1.0)
    fps_half, _ = measure()
    set_speed(1.0); time.sleep(1.0)
    print(f"   1.0x -> {fps_1x:.1f} fps, 0.5x -> {fps_half:.1f} fps")
    # The assertion a store-and-ignore implementation cannot pass.
    check("0.5x really slows the frame rate", fps_half < fps_1x * 0.75,
          f"1x={fps_1x:.1f} half={fps_half:.1f}")
    check("1x is a real rate, not a stall", fps_1x > 5, f"{fps_1x:.1f}")
    check("0.5x is a real rate, not a stall", fps_half > 2, f"{fps_half:.1f}")

    print("-- rendered: the control reflects the server")
    with sync_playwright() as pw:
        br = pw.chromium.launch(args=["--no-sandbox"])
        page = br.new_page(viewport={"width": 1800, "height": 1000})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE + "/", wait_until="networkidle")
        page.wait_for_timeout(3500)

        pos = page.inner_text("#transport-position")
        check("position readout shows frame / total", "/" in pos and pos != "—", pos)
        check("speed control enabled for a video", not page.is_disabled("#video-speed"))

        # Drive it as a user would, then confirm the SERVER changed, not just the
        # <select>. A control that only updates itself would pass the latter.
        page.select_option("#video-speed", "0.5")
        page.wait_for_timeout(1500)
        srv = source()
        check("selecting 0.5x reaches the server", srv.get("speed") == 0.5, str(srv.get("speed")))
        check("UI reflects 0.5x", page.input_value("#video-speed") == "0.5")

        page.reload(wait_until="networkidle")
        page.wait_for_timeout(3500)
        check("rate survives a reload", page.input_value("#video-speed") == "0.5",
              page.input_value("#video-speed"))

        # A live camera has no rate to set.
        req("/api/camera/start", "POST")
        time.sleep(3)
        page.wait_for_timeout(2500)
        check("speed disabled on a live source", page.is_disabled("#video-speed"))
        check("position reads as n/a on a live source",
              page.inner_text("#transport-position") == "—",
              page.inner_text("#transport-position"))

        check("no uncaught page errors", not errors, str(errors[:2]))
        br.close()

    req("/api/camera/start?filepath=" + CLIP, "POST")
    time.sleep(2)
    set_speed(1.0)

    print(f"\n{'FAILED: ' + ', '.join(_failed) if _failed else 'all P14 transport checks passed'}")
    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()
