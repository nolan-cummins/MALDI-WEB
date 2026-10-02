"""Measure the LIVE capture rate while recording, for an A/B of a config change.

The question this answers is narrow and specific: does the capture thread keep up
with the sensor while recording? Everything else in this repo is verified after
the fact, from the artefacts. Nothing was measuring the rate itself, which is how
a session could refuse frames and still be called lossless.

Sampling /api/state every 500 ms gives fps_measured on the capture thread's own
0.5 s window. The end-of-run CSV interval histogram is the harder number: fps is
an average and hides convoy stalls, whereas p95 inter-frame interval is exactly
what a stalled grab looks like.

Run against a server already using the camera:
    .venv\\Scripts\\python.exe tools\\live_rate_bench.py --seconds 90

Then compare the printed p95 between runs. Restart the server between runs --
these are process-level settings (cv2 threads, switch interval) and a running
server keeps the old values.
"""
import argparse
import csv
import json
import statistics
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = "http://localhost:8765"


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        return json.loads(r.read().decode())


def post(path, payload=None):
    body = json.dumps(payload or {}).encode()
    req = urllib.request.Request(BASE + path, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=90.0)
    ap.add_argument("--label", default="run")
    ap.add_argument("--no-record", action="store_true",
                    help="measure the idle rate first, without recording")
    args = ap.parse_args()

    st = get("/api/state")
    print(f"source={st.get('source_type')} device={st.get('devices', {}).get('camera')} "
          f"fps={st.get('fps_nominal')}")

    samples = []
    stop_at = time.time() + args.seconds
    rec = None
    if not args.no_record:
        rec = post("/api/record/start", {"fps": 30})
        print(f"recording -> {rec.get('session', '?').split(chr(92))[-1]}")

    while time.time() < stop_at:
        try:
            s = get("/api/state")
            samples.append((time.time(), s.get("fps_measured") or 0.0,
                            s.get("pool_drops_raw") or 0))
        except Exception as e:
            print(f"  sample failed: {e}")
        time.sleep(0.5)

    session = None
    if rec:
        stop = post("/api/record/stop")
        session = rec.get("session")
        out = stop.get("outputs", {})
        for k, v in out.items():
            print(f"  {k}: captured={v.get('captured')} dropped={v.get('dropped')} "
                  f"refused={v.get('feeds_refused')}")

    rates = [r for _, r, _ in samples if r > 0]
    drops = [d for _, _, d in samples]
    print(f"\n=== {args.label} ===")
    if rates:
        rates_sorted = sorted(rates)
        print(f"fps_measured  n={len(rates)} mean={statistics.mean(rates):7.1f} "
              f"median={rates_sorted[len(rates)//2]:7.1f} "
              f"p05={rates_sorted[int(0.05*len(rates))]:7.1f} "
              f"min={rates_sorted[0]:7.1f} max={rates_sorted[-1]:7.1f}")
    if len(drops) > 1:
        print(f"pool_drops_raw grew {drops[-1] - drops[0]} over the run")

    if session:
        csv_path = Path(session) / "data.csv"
        if csv_path.is_file():
            with csv_path.open() as fh:
                rows = list(csv.DictReader(fh))
            ts = [float(r["timestamp"]) for r in rows]
            src = [int(r["source_frame"]) for r in rows]
            d = sorted(b - a for a, b in zip(ts, ts[1:]) if b > a)
            contiguous = (src[-1] - src[0] + 1) == len(src)
            print(f"data.csv rows={len(rows)} contiguous={contiguous}")
            if d:
                print(f"inter-frame ms  p50={1000*d[len(d)//2]:6.2f} "
                      f"p95={1000*d[int(0.95*len(d))]:6.2f} "
                      f"p99={1000*d[int(0.99*len(d))]:6.2f} "
                      f"max={1000*d[-1]:6.2f}")
                print(f"effective fps   {1/statistics.mean(d):6.1f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
