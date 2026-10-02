"""Sustained sequential write/read, the number the recording plan depends on.

The spool costs the disk TWO touches per frame (write, then read back), so the
headline sequential spec is not the number that matters. This measures the
sustained rate past the SLC cache, which is what a multi-GB spool burst sees.
"""
import os, sys, time, tempfile, argparse

MB = 1024 * 1024
GB = 1024 * MB


def write_test(path, buf, total):
    n = 0
    t0 = time.perf_counter()
    with open(path, "wb", buffering=0) as f:
        while n < total:
            f.write(buf)
            n += len(buf)
        f.flush()
        os.fsync(f.fileno())
    return n, time.perf_counter() - t0


def read_test(path, buf, total):
    n = 0
    t0 = time.perf_counter()
    with open(path, "rb", buffering=0) as f:
        while n < total:
            chunk = f.read(len(buf))
            if not chunk:
                break
            n += len(chunk)
    return n, time.perf_counter() - t0


def spool_sim(path, buf, total):
    """Append-only then read back -- exactly what FrameSpool does per frame."""
    return write_test(path, buf, total)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--size-gb", type=float, default=8.0,
                    help="burst size; must exceed SLC cache to see sustained rate")
    ap.add_argument("--chunk-mb", type=int, default=2,
                    help="match the processed BGR frame at 1936x442 (2.57 MB)")
    a = ap.parse_args()

    total = int(a.size_gb * GB)
    buf = b"\xa5" * (a.chunk_mb * MB)

    with tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(__file__))) as td:
        p = os.path.join(td, "bench.raw")
        n, dt = write_test(p, buf, total)
        print(f"sustained WRITE  {n/dt/GB:6.2f} GB/s  "
              f"({n/MB:.0f} MB in {dt:.1f}s, chunk {a.chunk_mb} MB)")
        n, dt = read_test(p, buf, total)
        print(f"sustained READ   {n/dt/GB:6.2f} GB/s  ({n/MB:.0f} MB in {dt:.1f}s)")

        frame = 1936 * 442 * 3
        for fps in (165, 400, 434):
            raw = fps * 1936 * 442
            bgr = fps * frame
            print(f"  @{fps:>3} fps   raw write+read {2*raw/GB:5.2f} GB/s   "
                  f"raw+BGR {2*(raw+bgr)/GB:5.2f} GB/s")


if __name__ == "__main__":
    main()
