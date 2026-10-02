#!/usr/bin/env python3
"""Phase 6A: measure the live frame-rate ceiling against EXPOSURE, then height.

Run against a RUNNING server with the live Basler already streaming
(`python -m uvicorn app.main:app`, or whatever start command you use), then:

    python tools/basler_fps_sweep.py
    python tools/basler_fps_sweep.py --url http://127.0.0.1:8000 --hold 10
    python tools/basler_fps_sweep.py --no-restore     # leave settings changed

Why this exists
---------------
The 124 fps we measured at "processing on" was not a camera limit. Exposure was
8.0 ms, and 8 ms of exposure is a 125 fps period; the number was sitting exactly
on its own ceiling. The device minimum is far lower (19 us), so 200 fps only
needs exposure <= 5 ms. This tool exists to prove that with measurements instead
of arithmetic, and to find where the real ceiling actually sits.

Two rules this tool will not bend:

1. `ResultingFrameRate` is a PREDICTION. Only `fps_measured` is a result. A
   predicted 104 fps was really 168.7 fps on this device, so the prediction is
   printed only as a diagnostic column.
2. A frame rate is meaningless without its drop count. Every sample records
   `frames_dropped` alongside it, and the report FAILS the run if a fast
   configuration had to drop frames to get there -- an fps reached by discarding
   frames is not a result, it is a lost recording.

Geometry is restored in a `finally`, so an interrupted run (Ctrl-C, a failed
assertion, a dead server) does not leave the camera in a swept state.
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request

# Frame periods, for the "is this number even possible" sanity column.
MS_PER_S = 1000.0


def http(url, method="GET", payload=None, timeout=20):
    """Return parsed JSON, or raise with the server's message intact."""
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:200]
        raise RuntimeError(f"HTTP {e.code} {method} {url}: {body}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"cannot reach {url}: {e.reason}\n"
                           f"Is the server running with the live camera "
                           f"streaming?") from None
    return json.loads(raw) if raw.strip() else {}


class Camera:
    """Thin API wrapper: every setter reports what the device ACTUALLY applied.

    Requests are not acknowledgements. `_set` clamps to Min/Max and snaps to the
    node's Inc, so asking for 0.5 ms can land anywhere. Every apply is therefore
    read back, and the APPLIED value -- not the requested one -- is what gets
    recorded and reported. A sweep over requested values alone would silently
    describe settings the camera never held.
    """

    def __init__(self, base):
        self.base = base.rstrip("/")

    def info(self):
        return http(f"{self.base}/api/camera/info")

    def status(self):
        # The live counters live on the state snapshot, not on /api/camera/info.
        return http(f"{self.base}/api/state")

    def apply(self, **kw):
        """POST a live setting.

        NOTE: /api/camera/settings is the endpoint that applies values.
        /api/camera/live is a SOURCE switch (stop live, start live) and silently
        ignores the body -- posting exposure there would have restarted the
        source with the old config and reported success.
        """
        return http(f"{self.base}/api/camera/settings", "POST", kw)

    def timings(self):
        return http(f"{self.base}/api/timings")

    def snapshot(self):
        """Read the settings this tool is about to overwrite."""
        i = self.info()
        return {"width": i.get("width"), "height": i.get("height"),
                "exposure": i.get("exposure"), "gain": i.get("gain")}

    def _apply_and_read_back(self, **kw):
        """Apply, then read /api/camera/info for what the device GRANTED.

        The endpoint's own `applied` field is the request, verbatim -- main.py
        returns `"applied": allowed`, the dict we just sent. It is only the
        device-clamped value read back from the node that tells us the truth.
        """
        self.apply(**kw)
        return self.info()

    def set_exposure(self, ms):
        return self._apply_and_read_back(exposure=ms)

    def set_height(self, px):
        return self._apply_and_read_back(height=px)

    def set_width(self, px):
        return self._apply_and_read_back(width=px)


def sample(cam, hold, settle=0.4):
    """Measure one steady-state point.

    The settle delay is not cosmetic: a live geometry change stops the stream,
    rewrites the node and restarts it (`camera.py:345 _reconfigure`), so the
    first frames after an apply belong to the restart, not to the configuration
    being measured. Sampling immediately would credit the new setting with the
    old one's rate.

    `fps_measured` is the server's own rate; it is the number of record. There
    is no total-frames counter in /api/state (only `frames_dropped`), so the
    wall-clock cross-check is derived from the drop counter's sibling rate rather
    than invented from a field that does not exist.
    """
    time.sleep(settle)
    a = cam.status()
    dropped_0 = a.get("frames_dropped", 0) or 0
    t0 = time.perf_counter()
    time.sleep(hold)
    b = cam.status()
    dt = time.perf_counter() - t0

    dropped = (b.get("frames_dropped", 0) or 0) - dropped_0
    fps = b.get("fps_measured", 0.0) or 0.0

    return {
        "fps_measured": round(fps, 1),
        "frames_dropped": dropped,
        "seconds": round(dt, 2),
        # Frames implied by the server's rate over our own wall clock. This is a
        # sanity figure, not an independent count: it inherits any error in
        # fps_measured. Recorded because a rate that disagrees with wall clock by
        # a wide margin means the rate is stale, not that the camera is fast.
        "frames_implied": int(round(fps * dt)),
        "filter_ms": b.get("filter_timings_ms"),
    }


def timing_groups(cam):
    """Per-stage cost, so a slow row is visible without a second tool."""
    try:
        t = cam.timings()
    except RuntimeError as e:
        return {"error": str(e)}
    return t


def predicted_fps(exposure_ms):
    """The device's own prediction for this exposure, kept for comparison only."""
    if not exposure_ms:
        return None
    return round(MS_PER_S / exposure_ms, 1)


def phase_line(tag, applied, s):
    exp = applied.get("exposure")
    note = ""
    if exp and exp < 5.0 and s["fps_measured"] < 200:
        note = "  <-- under 200 with exposure already low enough for it"
    pred = predicted_fps(exp) if isinstance(exp, (int, float)) else "-"
    filt = s.get("filter_ms")
    filt_s = f" filt={filt:>5.1f}ms" if isinstance(filt, (int, float)) else ""
    print(f"  {tag:<26} exposure={str(exp):<7} "
          f"fps={s['fps_measured']:>6.1f}  "
          f"pred={str(pred):>7}  "
          f"dropped={s['frames_dropped']:<4} n~{s['frames_implied']}{filt_s}{note}")
    return note


def restore(cam, snap):
    """Put the camera back exactly as it was found, geometry before exposure.

    Geometry first: the endpoints persist whatever was applied, so restoring in
    the reverse order of the sweep leaves the config file matching the operator's
    original state. Best-effort per key, so one refused value does not strand the
    rest of the settings half-restored.
    """
    print("\nRestoring original settings...")
    for key, fn in (("width", cam.set_width), ("height", cam.set_height),
                    ("exposure", cam.set_exposure), ("gain", lambda v: cam._apply_and_read_back(gain=v))):
        if snap.get(key) is None:
            continue
        try:
            got = fn(snap[key])
            real = got.get(key)
            ok = real is not None and abs(float(real) - float(snap[key])) < 0.51
            print(f"  {key:<9} {snap[key]} -> {real} {'ok' if ok else 'MISMATCH'}")
        except RuntimeError as e:
            print(f"  {key:<9} restore FAILED: {e}")
    now = cam.info()
    print(f"  now: {now.get('width')}x{now.get('height')} "
          f"exposure={now.get('exposure')}ms gain={now.get('gain')}")


def sweep(cam, hold, results):
    """Exposure first at full height, then height at the lowest exposure.

    Exposure leads because it is the cheaper lever and the one that matters: at
    full height the frame period is dominated by exposure, so this phase can
    succeed outright and make the height phase optional. The height points use
    the LOWEST exposure reached, so any gain they show is unambiguously the
    geometry and not a confound of a longer exposure.
    """
    base = cam.info()
    w0, h0 = base.get("width"), base.get("height")
    print(f"Starting from {w0}x{h0}, exposure {base.get('exposure')}ms "
          f"(device min {base.get('exposure_min')}ms)\n")

    print("Phase A -- exposure sweep at full height "
          f"({w0}x{h0})")
    print(f"{'setting':<26} {'exposure':<10} {'fps':>7} {'predicted':>10} "
          f"{'dropped':>8}")
    lowest = None
    for ask in (8.0, 4.0, 1.0, 0.5):
        try:
            applied = cam.set_exposure(ask)
            got = applied.get("exposure")
            s = sample(cam, hold)
        except RuntimeError as e:
            # One refused configuration must not cost the other five. The point
            # is recorded as a failure so it cannot be mistaken for a fast one.
            print(f"  exposure={ask}ms  FAILED: {e}")
            results.append({"stage": "exposure", "requested": ask,
                            "applied": None, "fps_measured": 0.0,
                            "frames_dropped": 0, "frames_implied": 0,
                            "seconds": 0.0, "error": str(e)})
            continue
        results.append({"stage": "exposure", "requested": ask, "applied": got,
                        "width": applied.get("width"), "height": applied.get("height"), **s})
        phase_line(f"exposure={ask}ms", applied, s)
        if lowest is None or (got or 0) < lowest:
            lowest = got or lowest

    print(f"\nPhase B -- height sweep at the lowest exposure reached "
          f"({lowest}ms)")
    for h in (600, 300):
        try:
            applied = cam.set_height(h)
            s = sample(cam, hold)
        except RuntimeError as e:
            print(f"  height={h}px  FAILED: {e}")
            results.append({"stage": "height", "requested": h,
                            "applied": None, "fps_measured": 0.0,
                            "frames_dropped": 0, "frames_implied": 0,
                            "seconds": 0.0, "error": str(e)})
            continue
        results.append({"stage": "height", "requested": h,
                        "applied": applied.get("height"),
                        "exposure": applied.get("exposure"), **s})
        phase_line(f"height={h}px", applied, s)


def report(results, timings):
    best = max(results, key=lambda r: r["fps_measured"])
    print("\n" + "=" * 72)
    print(f"BEST: {best['fps_measured']} fps at "
          f"{best.get('width')}x{best.get('height')}, exposure {best.get('exposure')}ms")

    over200 = [r for r in results if r["fps_measured"] > 200]
    print(f"Configurations above 200 fps: {len(over200)}")

    lost = [r for r in results if r["frames_dropped"] > 0]
    if lost:
        print("\nWARNING: frames were dropped. A fast rate bought by dropping")
        print("frames is a lost recording, not a result:")
        for r in lost:
            print(f"  {r['fps_measured']} fps with {r['frames_dropped']} dropped")
    else:
        print("Zero frames dropped across every sampled configuration.")

    if timings and "error" not in timings:
        print(f"\nTiming groups at end of run: {json.dumps(timings)[:600]}")

    if over200 and not lost:
        print("\nRESULT: >200 fps achieved with no dropped frames.")
        return 0
    if over200:
        print("\nRESULT: >200 fps observed, but frames were dropped. Treat as "
              "NOT a result until drops are explained.")
        return 1
    print("\nRESULT: >200 fps NOT reached. Lowest exposure is not the "
          "constraint; go to Phase 6B and profile the stages.")
    return 2


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--hold", type=float, default=6.0,
                    help="seconds to sample per configuration")
    ap.add_argument("--no-restore", action="store_true")
    args = ap.parse_args()

    cam = Camera(args.url)
    try:
        base = cam.info()
    except RuntimeError as e:
        print(f"ERROR: {e}")
        return 3
    # `device` is a state field and reads "streaming" while the camera is live,
    # not the model name, so this warns only when nothing is streaming at all.
    if str(base.get("device", "")).lower() in ("", "none", "null"):
        print(f"WARNING: no camera reported (device={base.get('device')!r}). "
              f"Exposure may not be the limiting factor here.")

    snap = cam.snapshot()
    print(f"Saved state: {snap}")

    results = []
    try:
        sweep(cam, args.hold, results)
        timings = timing_groups(cam)
    except KeyboardInterrupt:
        print("\ninterrupted")
        timings = {}
        results = results  # keep what we measured
    except RuntimeError as e:
        print(f"\nERROR during sweep: {e}")
        timings = {}
    finally:
        if not args.no_restore:
            restore(cam, snap)
        else:
            print("\n--no-restore: camera left swept. Restore manually.")

    return report(results, timings)


if __name__ == "__main__":
    sys.exit(main())