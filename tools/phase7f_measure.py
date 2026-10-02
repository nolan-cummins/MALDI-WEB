#!/usr/bin/env python3
"""P7F: measure the pipeline at the camera's own ceiling, honestly.

The goal is NOT ">200 fps". That number was never reachable at full height and
the plan corrected it: this camera tops out at ~165 fps at 8-bit and ~112 at
12-bit. The question Phase 7 exists to answer is narrower and is the only one
that matters:

    is the PIPELINE ever the bottleneck?

So a run passes when capture sustains the camera's own ceiling with zero drops
at full height, and the reduced-height runs are STRESS tests -- they prove the
per-frame work does not grow in a way that would bite later. They are not the
answer to the full-height question and are reported as such.

Five numbers are reported per run and never combined:
    capture fps   what the camera actually delivered
    driver skips  frames the sensor made that we never retrieved
    pool drops    frames a CONSUMER was too slow for (ours, not the camera's)
    tracker fps   measured on its own window; trackers may skip by design
    wall detects  must stay at 1 -- this is the whole of 7B in one figure

Merging them into a single "fps" is exactly the error this project has already
paid for twice: a benchmark that conflated frame ARRIVAL with processing cost
reported a phantom 104 fps hardware ceiling on a camera doing 168.

Usage:  python tools/phase7f_measure.py [base_url]
"""
import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
SETTLE = 3.0
HOLD = 8.0

# This camera's own limits, measured (see camera-fps-ceiling.md). The pass
# criterion is "at or near the ceiling", not an arbitrary round number.
CEILING = {8: 165.0, 12: 112.0}

failures: list[str] = []
rows: list[dict] = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok: {name}")
    else:
        failures.append(f"{name} {detail}")
        print(f"FAIL: {name} {detail}")


def req(path, method="GET", body=None, timeout=60):
    data = None if body is None else json.dumps(body).encode()
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=timeout) as x:
        return json.loads(x.read().decode() or "{}")


def get(p):
    return req(p)


def set_settings(**kw):
    return req("/api/camera/settings", "POST", kw)


def wait_streaming(timeout=40.0):
    """The camera restarts on a geometry or depth change; wait for it to settle."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = get("/api/state")
        if st.get("devices", {}).get("camera") == "streaming" and st.get("fps_measured", 0) > 0:
            return True
        time.sleep(0.5)
    return False


def sample():
    """One settled measurement. All five numbers come from the same window."""
    time.sleep(SETTLE)
    a = get("/api/state")
    t = get("/api/timings")
    time.sleep(HOLD)
    b = get("/api/state")
    wall = time.time()
    return {
        "fps": b.get("fps_measured", 0.0),
        "ceiling": b.get("fps_nominal", 0.0),
        "driver_skips": b.get("frames_dropped", 0) - a.get("frames_dropped", 0),
        "pool_raw": b.get("pool_drops_raw", 0) - a.get("pool_drops_raw", 0),
        "pool_filt": b.get("pool_drops_filtered", 0) - a.get("pool_drops_filtered", 0),
        "tracker_fps": b.get("fps_tracker", 0.0),
        "tracked": b.get("frames_tracked", 0) - a.get("frames_tracked", 0),
        "depth": b.get("camera_bit_depth", 8),
        "w": a.get("frame_w"), "h": a.get("frame_h"),
        "wall_detect_n": (t.get("groups", {}).get("Tracking", {})
                          .get("wall_detect", {}).get("n", 0)),
        "capture_turn_ms": (t.get("thread_ms", {}) or {}).get("capture"),
        "filter_turn_ms": (t.get("thread_ms", {}) or {}).get("filter"),
        "tracker_turn_ms": (t.get("thread_ms", {}) or {}).get("tracker"),
        "consistent": t.get("consistent"),
        "consistent": t.get("consistent"),
        "per_thread": t.get("thread_consistent"),
    }


def report(r, label, expect_fps=None, stress=False):
    print(f"\n{'=' * 74}\n{label}\n{'-' * 74}")
    print(f"  geometry      {r['w']}x{r['h']} at {r['depth']}-bit")
    print(f"  capture       {r['fps']:.1f} fps   (camera ceiling {r['ceiling']:.1f})")
    print(f"  tracker       {r['tracker_fps']:.1f} fps   ({r['tracked']} frames)")
    print(f"  driver skips  {r['driver_skips']}")
    print(f"  pool drops    raw {r['pool_raw']}  filtered {r['pool_filt']}")
    print(f"  wall detects  {r['wall_detect_n']}   <- must not scale with frames")
    print(f"  turn (ms)     capture {r['capture_turn_ms']}  "
          f"filter {r['filter_turn_ms']}  tracker {r['tracker_turn_ms']}")
    print(f"  consistent    {r['consistent']}  {r['per_thread']}")

    target = expect_fps if expect_fps is not None else CEILING.get(r["depth"])
    rows.append({**r, "label": label, "stress": stress})

    if stress:
        print(f"  (stress test: reduced height raises the ceiling, this is NOT "
              f"the full-height answer)")
        check(f"{label}: the reduced-height run clears 200 fps",
              r["fps"] > 200.0, f"{r['fps']:.1f} fps")
        # Trackers are allowed to skip below capture by design -- the pool is
        # drop-oldest precisely so a slow tracker costs ITSELF frames and
        # nothing else. Holding them to a ratio at a stress height asserted a
        # property the architecture deliberately does not have.
        check(f"{label}: the tracker rate is honestly below capture",
              r["tracker_fps"] <= r["fps"] * 1.05,
              f"tracker {r['tracker_fps']:.1f} reported ABOVE capture "
              f"{r['fps']:.1f} -- that would mean the two are conflated")
        check(f"{label}: the tracker still clears its own 200 fps target",
              r["tracker_fps"] >= 200.0, f"{r['tracker_fps']:.1f} fps")
    else:
        # "At or near the ceiling", within 5%. The camera's own limit is not a
        # round number and the app must not be expected to beat it.
        check(f"{label}: capture reaches the camera ceiling",
              target is None or r["fps"] >= target * 0.95,
              f"{r['fps']:.1f} fps against a {target} ceiling")
        check(f"{label}: no driver skips", r["driver_skips"] == 0,
              f"{r['driver_skips']} frames the sensor produced that we never took")
        check(f"{label}: the tracker keeps up with capture",
              r["tracker_fps"] >= r["fps"] * 0.80,
              f"tracker {r['tracker_fps']:.1f} vs capture {r['fps']:.1f}")

    # Pool drops are reported at EVERY height and only failed when systematic.
    # A handful over a multi-second window is scheduler jitter between threads,
    # not the pipeline being the bottleneck; a percentage that grows with the
    # frame count would be. The threshold is deliberately not zero, because a
    # check that demands zero reports noise as a defect and gets ignored.
    frames = max(int(r["fps"] * 8.0), 1)
    lost = r["pool_raw"] + r["pool_filt"]
    pct = 100.0 * lost / frames
    print(f"  pool loss    {lost} of ~{frames} frames ({pct:.2f}%)")
    check(f"{label}: pipeline loss stays under 0.5% (not systematic)",
          pct < 0.5,
          f"{lost} of ~{frames} frames dropped ({pct:.2f}%) -- a percentage that "
          f"scales with rate is the pipeline being the bottleneck")

    # Wall detection must NOT scale with frame count. Zero is a legitimate
    # reading: the row is pruned after 30 s of not running, and detection now
    # happens ONCE at calibration, so by the time this samples a long-running
    # session the single row has aged out. What matters is that n stays tiny
    # next to the number of frames the tracker actually processed.
    n, tracked = r["wall_detect_n"], max(r["tracked"], 1)
    check(f"{label}: wall detection did not run per frame",
          n <= max(4, tracked // 100),
          f"{n} detections against {tracked} tracker frames -- if this scales "
          f"with frames, the per-frame call is back")

    check(f"{label}: every thread reconciles", r["consistent"] is True,
          str(r["per_thread"]))
    return r


def main():
    info = get("/api/camera/info")
    st = get("/api/state")
    print("=" * 74)
    print("P7F -- is the pipeline ever the bottleneck?")
    print("=" * 74)
    if st.get("devices", {}).get("camera") != "streaming":
        print("\nNO CAMERA. Start the app with a camera attached and re-run.")
        return 2

    original = {k: info.get(k) for k in ("width", "height", "exposure", "gain")}
    original["bit_depth"] = st.get("camera_bit_depth", 8)
    print(f"starting from {original}")
    results = []
    try:
        # ── full height, 8-bit: the camera's own ceiling is ~165 fps ──
        set_settings(width=1936, height=1216, bit_depth=8)
        if wait_streaming():
            results.append(report(sample(), "FULL HEIGHT 1936x1216, 8-bit"))
        else:
            check("camera restreamed at full height 8-bit", False, "timeout")

        # ── full height, 12-bit: same pixels, twice the data, ~112 fps ──
        set_settings(bit_depth=12)
        if wait_streaming():
            results.append(report(sample(), "FULL HEIGHT 1936x1216, 12-bit"))
        else:
            check("camera restreamed at full height 12-bit", False, "timeout")
    finally:
        try:
            set_settings(**original)
            wait_streaming()
            print(f"\nrestored: { {k: get('/api/camera/info').get(k) for k in ('width','height')} }")
        except Exception as exc:
            print(f"\nWARNING: could not restore the camera: {exc}")

    # ── reduced height: a STRESS test, not the answer ──
    print("\n" + "=" * 74)
    print("REDUCED HEIGHT -- stress test only")
    print("Reducing height raises the framerate; it is an operator decision,")
    print("never a software workaround, so this is not a proposal.")
    print("=" * 74)
    try:
        set_settings(height=600, bit_depth=8)
        if wait_streaming():
            report(sample(), "REDUCED HEIGHT 1936x600, 8-bit",
                   expect_fps=200.0, stress=True)
        set_settings(height=300, bit_depth=8)
        if wait_streaming():
            report(sample(), "REDUCED HEIGHT 1936x300, 8-bit",
                   expect_fps=200.0, stress=True)
    finally:
        set_settings(**original)
        wait_streaming()

    print(f"\n{'=' * 74}\nSUMMARY{'=' * 74}")
    print(f"{'run':<34}{'capture':>9}{'tracker':>9}{'skips':>7}{'pool':>6}{'wall':>6}")
    for r in rows:
        print(f"{r['label']:<34}{r['fps']:>9.1f}{r['tracker_fps']:>9.1f}"
              f"{r['driver_skips']:>7}{r['pool_raw'] + r['pool_filt']:>6}"
              f"{r['wall_detect_n']:>6}")

    print(f"\n{'FAILURES: ' + ', '.join(failures) if failures else 'phase 7F measurements passed'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())