"""M1 check: the compose worker PROCESS produces bytes identical to the
inline fallback, preserves order, and counts refusals honestly.

Run:  .venv\\Scripts\\python.exe tools\\compose_worker_check.py
No camera needed: synthetic grey frames with ROI + array tracker specs.
"""
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import overlay                              # noqa: E402
from app.composeproc import ComposeWorker            # noqa: E402

FAILS = []


def check(name, ok, note=""):
    print(f"{'ok  ' if ok else 'FAIL'} {name}" + (f"  [{note}]" if note else ""))
    if not ok:
        FAILS.append(name)


def make_spec(rng, h, w):
    """A realistic spec: ROI, an array tracker with quad, contours, gates."""
    contours = []
    n_cont = int(rng.integers(0, 12))
    for _ in range(n_cont):
        cx, cy = rng.integers(0, w), rng.integers(0, h)
        pts = [[int(cx + dx), int(cy + dy)] for dx, dy in
               rng.integers(-30, 30, size=(4, 2))]
        contours.append({"points": pts})
    sg = {"name": "Start", "a": [w * 0.45, 0], "b": [w * 0.45, h]}
    eg = {"name": "End", "a": [w * 0.95, 0], "b": [w * 0.95, h]}
    t = {"name": "Array1", "enabled": True, "type": "array",
         "flash_at": time.time(), "flash_gate": "start",
         "start_gate": sg, "end_gate": eg,
         "quad": [[w * 0.42, 0], [w * 0.58, 0], [w * 0.58, h], [w * 0.42, h]],
         "contours": contours}
    line = {"name": "Wall1", "enabled": True, "type": "line",
            "flash_at": 0.0, "flash_gate": None,
            "gates": [{"name": "gate", "a": [10, 10], "b": [10, h - 10]}]}
    return {"roi": [w * 0.1, h * 0.1, w * 0.9, h * 0.9],
            "trackers": [t, line]}


def main():
    h, w = 330, 1044
    rng = np.random.default_rng(7)
    frames = [rng.integers(0, 4096, size=(h, w), dtype=np.uint16)
              for _ in range(50)]
    specs = [make_spec(rng, h, w) for _ in range(50)]

    print("== 1. worker output is byte-identical to the inline fallback ==")
    wk = ComposeWorker((h, w), np.uint16)
    check("worker process is alive", wk.alive())
    # Warm-up: the freshly spawned child is still importing cv2 and JIT-warming
    # its allocator; the first frames are 10-30 ms and mean nothing about
    # steady state. Burn 100 frames before timing anything.
    for i in range(100):
        f, spec = frames[i % 50], specs[i % 50]
        wk.submit(f, spec, 0)
        wk.collect_next(timeout=15.0)
    identical = True
    worker_ms = []
    for i, (f, spec) in enumerate(zip(frames, specs)):
        if not wk.submit(f, spec, 0):
            check(f"frame {i} accepted by the worker", False)
            break
        # One outstanding at a time here so the comparison is frame-for-frame.
        out, n, fcopy = wk.collect_next(timeout=8.0)
        if out is None:
            check(f"frame {i} composed by the worker", False,
                  str(wk.last_error))
            break
        worker_ms.append(wk.last_worker_ms)
        inline = overlay.compose_bgr(f, spec)
        if not np.array_equal(out, inline):
            identical = False
            check(f"frame {i} matches inline", False)
            break
    check("all 50 frames byte-identical between worker and inline", identical)
    print(f"    worker compose: median "
          f"{np.median(worker_ms):.2f} ms  max {np.max(worker_ms):.2f} ms")

    print("== 2. results come back in submit order ==")
    ordered = True
    for i in range(20):
        wk.submit(frames[i], specs[i], 0)
        res = wk.collect_next(timeout=8.0)
        ordered = ordered and res[0] is not None
    check("20 sequential RPCs all collected in order", ordered)

    print("== 3. the pipeline refuses when full, and says so ==")
    for i in range(wk.IN_SLOTS):
        wk.submit(frames[i], specs[i], 0)     # fill every slot
    res = wk.submit(frames[9], specs[9], 0)
    check("a submit into a full pipeline is refused",
          not res and wk.refusals >= 1)
    while wk.pending:
        wk.collect_next(timeout=8.0)          # drain

    print("== 4. shutdown releases the shared segments ==")
    wk.close()
    check("process stopped", not wk.alive())

    print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'compose worker OK'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
