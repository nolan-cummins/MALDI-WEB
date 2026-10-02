"""RamSpool: FIFO order, bounds, and the semantics the disk spool guarantees.

Phase 3 replaces the disk spool with this. The properties the disk spool was
trusted for must hold identically, or a recording that used to be lossless
becomes lossy in a new and less visible way.

Run:  .venv\\Scripts\\python.exe tools\\ram_spool_check.py
"""
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np                                   # noqa: E402
from app.video import RamSpool, FrameSpool, DEFAULT_RING_MAX_FRAMES  # noqa: E402

_fails = []


def check(name, ok, detail=""):
    print(f"{'ok  ' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))
    if not ok:
        _fails.append(name)


def main():
    W, H = 64, 48
    fb = W * H
    rng = np.random.default_rng(7)
    frames = [rng.integers(0, 256, (H, W), dtype=np.uint8) for _ in range(40)]

    with tempfile.TemporaryDirectory() as td:
        # --- order and content: a FIFO that reorders frames is worse than one
        # that drops them, because the join key (source_frame) then lies.
        sp = RamSpool(Path(td), fb)
        for f in frames:
            assert sp.put(f), "put refused below the bound"
        check("nothing is dropped below the bound", sp.stats()["dropped"] == 0,
              f"dropped={sp.stats()['dropped']}")
        check("depth equals the number put in", sp.depth == len(frames),
              f"{sp.depth} vs {len(frames)}")
        sp.close()
        out = []
        while True:
            d = sp.get(timeout=0.05)
            if d is None:
                break
            out.append(d)
        check("get() returns every frame exactly once", len(out) == len(frames),
              f"{len(out)} vs {len(frames)}")
        check("frames come back in the order they went in",
              all(np.array_equal(np.frombuffer(out[i], np.uint8).reshape(H, W),
                                 frames[i]) for i in range(len(frames))))
        check("get() returns None once closed and drained",
              sp.get(timeout=0.05) is None)
        check("stats captured counts frames ACCEPTED, not depth",
              sp.stats()["captured"] == len(frames),
              f"captured={sp.stats()['captured']} -- a finished recording "
              f"reports this as its frame count")
        check("stats encoded counts frames CONSUMED",
              sp.stats()["encoded"] == len(frames))
        check("peak_depth is the high-water mark",
              sp.stats()["peak_depth"] == len(frames))

    # --- the byte bound refuses and counts, it does not grow without limit.
    with tempfile.TemporaryDirectory() as td:
        sp = RamSpool(Path(td), fb, limit_bytes=fb * 5)
        accepted = sum(1 for _ in range(50) if sp.put(frames[0]))
        check("the BYTE bound binds and is counted",
              accepted == 5 and sp.stats()["dropped"] == 45,
              f"accepted={accepted} dropped={sp.stats()['dropped']}")
        check("depth never exceeded the bound", sp.depth == 5)

    # --- the frame-count backstop binds for payloads the byte budget would not.
    with tempfile.TemporaryDirectory() as td:
        sp = RamSpool(Path(td), 16, limit_bytes=1 << 30,
                      max_frames=8)
        accepted = sum(1 for _ in range(40) if sp.put(np.zeros(16, np.uint8)))
        check("the frame-count backstop binds against a tiny payload",
              accepted == 8, f"accepted={accepted}")

    # --- a wrong-sized frame is refused loudly, never silently misframed.
    with tempfile.TemporaryDirectory() as td:
        sp = RamSpool(Path(td), fb)
        sp.put(frames[0])
        bad = sp.put(np.zeros((H, W, 3), np.uint8))
        check("a wrong-sized frame is refused", bad is False)
        check("and counted as a size mismatch", sp.stats()["size_mismatch"] == 1,
              f"size_mismatch={sp.stats()['size_mismatch']}")
        check("and it did not enter the queue", sp.depth == 1)

    # --- the producer must never block. This is the property that keeps a slow
    # encoder from stalling the recording thread, and the reason the old
    # drop-oldest pools cannot be used here.
    with tempfile.TemporaryDirectory() as td:
        sp = RamSpool(Path(td), fb, limit_bytes=fb * 4)
        t0 = time.perf_counter()
        for _ in range(2000):
            sp.put(frames[0])
        dt = time.perf_counter() - t0
        check("a full ring refuses without blocking",
              dt < 1.0, f"2000 puts into a 4-frame ring took {dt * 1000:.1f} ms")

    # --- a blocked reader is woken by close(), so stop() cannot hang.
    with tempfile.TemporaryDirectory() as td:
        sp = RamSpool(Path(td), fb)
        got = []

        def reader():
            got.append(sp.get(timeout=5.0))

        th = threading.Thread(target=reader)
        th.start()
        time.sleep(0.15)
        t0 = time.perf_counter()
        sp.close()
        th.join(timeout=2.0)
        check("close() wakes a blocked reader", not th.is_alive(),
              f"reader still blocked after {time.perf_counter() - t0:.2f}s")
        check("and that reader got None, not a frame",
              got == [None], f"got={got}")

    # --- the RAM spool must be a drop-in for the disk one. `depth` is a PROPERTY
    # on both, so it is compared as an attribute, not as a callable.
    for name in ("put", "get", "close", "clear", "stats"):
        check(f"RamSpool implements {name}() like FrameSpool",
              callable(getattr(RamSpool, name)) and callable(getattr(FrameSpool, name)))
    check("depth is a property on both spools",
          isinstance(RamSpool.depth, property) and isinstance(FrameSpool.depth, property),
          f"RamSpool.depth is {type(RamSpool.depth).__name__}, "
          f"FrameSpool.depth is {type(FrameSpool.depth).__name__}")

    # --- get() must BLOCK on an empty spool, not time out --------------------
    # This is the bug that made raw.mkv 0 MB: _feeder_loop reads one None as
    # "closed, stop feeding" and exits for good, so a get() that returns None
    # when the ring is merely empty kills the feeder before the first frame
    # arrives. FrameSpool.get() has always looped until data or close; a
    # drop-in replacement has to as well.
    #
    # The reader must be given a timeout LONGER than the get()'s own, otherwise
    # a blocking implementation and a timing-out one are indistinguishable --
    # the first version of this check passed against the bug for exactly that
    # reason. It is proved against the real bug by tools/_revert_get.py.
    with tempfile.TemporaryDirectory() as td:
        sp = RamSpool(Path(td), fb)
        got = []
        done = threading.Event()

        def slow_reader():
            got.append(sp.get(timeout=5.0))   # 20x the 0.25 s default
            done.set()

        th = threading.Thread(target=slow_reader, daemon=True)
        th.start()
        time.sleep(0.8)          # three whole default timeouts
        check("get() on an EMPTY spool blocks instead of timing out",
              th.is_alive() and got == [] and not done.is_set(),
              f"returned {got} after 0.8 s -- _feeder_loop would treat that "
              f"None as 'closed' and exit before the first frame")
        sp.put(frames[0])
        th.join(timeout=3.0)
        check("and returns the frame once one arrives",
              not th.is_alive() and len(got) == 1
              and np.array_equal(np.frombuffer(got[0], np.uint8).reshape(H, W),
                                 frames[0]),
              f"got={len(got)} frames")

    # The same thing through the real feeder, which is where it actually bit.
    with tempfile.TemporaryDirectory() as td:
        sp = RamSpool(Path(td), fb)
        feeder_saw = []

        def fake_feeder(spool):
            while True:
                data = spool.get()
                if data is None:
                    break
                feeder_saw.append(1)

        th = threading.Thread(target=fake_feeder, args=(sp,), daemon=True)
        th.start()
        time.sleep(0.6)
        sp.put(frames[1])
        sp.put(frames[2])
        time.sleep(0.3)
        check("a feeder survives an idle gap and keeps consuming",
              len(feeder_saw) == 2, f"feeder consumed {len(feeder_saw)} frames")
        sp.close()
        th.join(timeout=3.0)
        check("and exits cleanly once closed", not th.is_alive())
    check("the default ring depth is a jitter buffer, not a session",
          16 <= DEFAULT_RING_MAX_FRAMES <= 4096,
          f"{DEFAULT_RING_MAX_FRAMES} frames")

    print(f"\n{'FAILED: ' + ', '.join(_fails) if _fails else 'RamSpool is correct'}")
    return 1 if _fails else 0


if __name__ == "__main__":
    sys.exit(main())
