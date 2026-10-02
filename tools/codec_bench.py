"""Which LOSSLESS codec can keep up with 434 fps of REAL camera data?

Everything before this measured the wrong pixels. `nullsrc` (a constant field)
said 620 fps for FFV1; uniform random noise said 214 fps. Real frames off this
camera at exposure 20 us sit at a zlib-1 ratio of 0.471 -- real image structure,
between the two, and the only one of the three that transfers.

Two methodology rules, both learned the hard way here:

  * Run it UNDER LOAD. The recording competes with the capture thread for the
    same cores, so an idle-machine number is the number that does not matter.
  * Losslessness is VERIFIED, not assumed. Every candidate is decoded and
    compared byte-for-byte against the source. A codec that looks fast and
    quietly drops low bits is worse than no codec for a science copy.

Run:  .venv\\Scripts\\python.exe tools\\codec_bench.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
TARGET_FPS = 434


def _burn(stop):
    """Stand in for the live pipeline's competing threads.

    The measured capture-thread cost is ~2.1 ms per frame at 434 fps, about
    90% of one core, plus filter and tracker work. Approximating that is what
    makes the encoder number transfer.
    """
    x = np.random.default_rng(0).integers(0, 256, (256, 256), dtype=np.uint8)
    while not stop.is_set():
        for _ in range(40):
            x = (x.astype(np.uint16) * 3 + 7).astype(np.uint8)
        _ = x.mean()


def build_load(n_threads, stop):
    ts = []
    for _ in range(n_threads):
        t = threading.Thread(target=_burn, args=(stop,), daemon=True)
        t.start()
        ts.append(t)
    return ts


def encode_and_verify(frames, args, pix_fmt="gray"):
    """Encode through a pipe, decode back, and check it is BIT-EXACT.

    Returns (fps, output_mb, lossless, note).
    """
    h, w = frames.shape[1:3]
    td = tempfile.mkdtemp(dir=str(HERE))
    out = os.path.join(td, "t.mkv")
    cmd = (["ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", pix_fmt,
            "-s", f"{w}x{h}", "-r", str(TARGET_FPS), "-i", "pipe:0"]
           + args + ["-f", "matroska", "-y", out])
    t0 = time.perf_counter()
    try:
        pr = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                              stderr=subprocess.PIPE)
        # A codec that rejects the pixel format (as the NVENC lossless modes do
        # on gray) dies at once, and the write raises BrokenPipeError. That is
        # a clean "this option is unavailable", not a crash to propagate.
        try:
            for f in frames:
                pr.stdin.write(np.ascontiguousarray(f).tobytes())
            pr.stdin.close()
        except BrokenPipeError:
            pass
        err = pr.communicate(timeout=600)[1].decode(errors="replace")[:200]
        dt = time.perf_counter() - t0
        if pr.returncode != 0:
            return 0.0, 0.0, False, f"exit {pr.returncode}: {err.strip()[:70]}"
        fps = len(frames) / dt
        mb = os.path.getsize(out) / 1048576
        dcmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", out,
                "-f", "rawvideo", "-pix_fmt", pix_fmt, "pipe:1"]
        dp = subprocess.run(dcmd, capture_output=True, timeout=600)
        got = np.frombuffer(dp.stdout, np.uint8)
        want = np.ascontiguousarray(frames).tobytes()
        lossless = len(got) == len(want) and got.tobytes() == want
        note = "" if lossless else f"NOT bit-exact ({len(got)} vs {len(want)} B)"
        return fps, mb, lossless, note
    except subprocess.TimeoutExpired:
        return 0.0, 0.0, False, "timed out"
    finally:
        shutil.rmtree(td, ignore_errors=True)


CANDIDATES = [
    # (label, ffmpeg args) -- every one of these claims to be lossless
    ("ffv1 l3 auto-threads", ["-c:v", "ffv1", "-level", "3"]),
    ("ffv1 l3 threads=4", ["-c:v", "ffv1", "-level", "3", "-threads", "4"]),
    ("ffv1 l3 threads=2", ["-c:v", "ffv1", "-level", "3", "-threads", "2"]),
    ("ffv1 l3 threads=1", ["-c:v", "ffv1", "-level", "3", "-threads", "1"]),
    ("ffv1 l1 auto", ["-c:v", "ffv1", "-level", "1"]),
    ("ffv1 l3 slices=8", ["-c:v", "ffv1", "-level", "3", "-slices", "8"]),
    ("h264_nvenc lossless", ["-c:v", "h264_nvenc", "-preset", "p1",
                             "-rc", "lossless", "-qp", "0"]),
    ("hevc_nvenc lossless", ["-c:v", "hevc_nvenc", "-preset", "p1",
                             "-rc", "lossless", "-qp", "0"]),
    ("libx264 qp0 ultrafast", ["-c:v", "libx264", "-qp", "0",
                               "-preset", "ultrafast"]),
    ("libx264rgb qp0", ["-c:v", "libx264rgb", "-qp", "0",
                        "-preset", "ultrafast"]),
]


def main():
    path = HERE / "real_frames.npy"
    if not path.is_file():
        print("run tools/grab_real_frames.py first")
        return 1
    frames = np.ascontiguousarray(np.load(path))
    r = [len(zlib.compress(f.tobytes(), 1)) / f.nbytes for f in frames[:30]]
    print(f"source {frames.shape}  zlib-1 ratio {np.mean(r):.3f}  "
          f"{frames.nbytes / len(frames) / 1048576:.2f} MB/frame")
    print(f"target {TARGET_FPS} fps, verified bit-exact, under load\n")

    test = frames[:min(len(frames), 700)]
    stop = threading.Event()
    build_load(3, stop)
    time.sleep(0.5)
    rows = []
    try:
        for label, args in CANDIDATES:
            fps, mb, lossless, note = encode_and_verify(test, args)
            verdict = "LOSSLESS" if lossless else "LOSSY/FAIL"
            flag = "OK " if (lossless and fps >= TARGET_FPS * 1.1) else "-- "
            print(f"{flag}{label:24s} {fps:6.0f} fps {mb:8.1f} MB  "
                  f"{verdict} {note}")
            rows.append((label, fps, lossless))
    finally:
        stop.set()
        time.sleep(0.2)

    print()
    good = [x for x in rows if x[2] and x[1] >= TARGET_FPS * 1.1]
    if good:
        best = max(good, key=lambda x: x[1])
        print(f"VERDICT: {best[0]} sustains {best[1]:.0f} fps lossless "
              f"(target {TARGET_FPS}).")
    else:
        f = max(rows, key=lambda x: x[1])
        print(f"VERDICT: nothing sustains {TARGET_FPS} fps lossless. "
              f"Fastest {f[0]} at {f[1]:.0f} fps "
              f"({'lossless' if f[2] else 'NOT lossless'}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
