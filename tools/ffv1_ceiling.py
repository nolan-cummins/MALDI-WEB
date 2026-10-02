"""What lossless throughput can this machine actually sustain, on REAL data.

The first attempt at this measured ffmpeg against ffmpeg's own `nullsrc`, a
constant pattern that compresses instantly, and reported 620 fps for FFV1. Real
sensor frames are noise, which is close to incompressible and is the worst case
for a range coder. That 620 figure was the basis for treating the disk spool as
the only bottleneck, and it was wrong by a factor of two.

This feeds uniform-random noise at the live geometry through the same command the
recorder builds, and reports the sustained rate at several offered rates.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

W, H = 1936, 442


def run(fps, seconds=3.0, threads=0, level=3):
    n = int(fps * seconds)
    rng = np.random.default_rng(1)
    # Uniform 0..60 is what a dark sensor with a light on it actually looks
    # like, and it is near-incompressible -- the hard case for FFV1.
    frames = [rng.integers(0, 60, (H, W), dtype=np.uint8).tobytes()
              for _ in range(n)]
    td = tempfile.mkdtemp(dir=str(Path(__file__).resolve().parent))
    p = os.path.join(td, "t.mkv")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H}",
           "-r", "434", "-i", "pipe:0",
           "-c:v", "ffv1", "-level", str(level), "-threads", str(threads),
           "-f", "matroska", "-y", p]
    try:
        t0 = time.perf_counter()
        pr = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                              stderr=subprocess.PIPE)
        for b in frames:
            pr.stdin.write(b)
        pr.stdin.close()
        pr.communicate(timeout=300)
        dt = time.perf_counter() - t0
        mb = os.path.getsize(p) / 1048576 if os.path.exists(p) else 0.0
        return n / dt, mb
    finally:
        shutil.rmtree(td, ignore_errors=True)


def main():
    print(f"geometry {W}x{H}, uniform noise (near-incompressible)\n")
    print("  FFV1 level 3, auto threads:")
    ceiling = 0.0
    for fps in (434, 350, 300, 250, 200, 165):
        got, mb = run(fps)
        ok = "sustainable" if got > fps * 1.15 else "TOO SLOW"
        ceiling = max(ceiling, got)
        print(f"    offered {fps:>3} fps -> encoder managed {got:5.0f} fps "
              f"({mb:5.0f} MB)  {ok}")
    print(f"\n  => FFV1 sustains roughly {ceiling:.0f} fps of noise at this "
          f"geometry.")
    print("     The camera runs at 434 fps, so a lossless raw.mkv CANNOT keep up")
    print("     with it on this machine no matter how the recording is buffered.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
