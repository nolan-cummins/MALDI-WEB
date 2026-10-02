"""Run the EXACT ffmpeg argv the server built for raw.mkv, offline.

The live raw ffmpeg sits at 0.0 s of CPU while its hevc sibling uses 18 s, so
it is alive and not encoding. This feeds the same command the same real frames
so the fault can be pinned to the COMMAND rather than to the live pipeline.

Writes tools/exact_raw.mkv and reports exit code, wall time and frame count.
"""
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
OUT = HERE / "exact_raw.mkv"

# Byte-for-byte the argv ffprobe_procs printed for the raw saver.
CMD = ["ffmpeg", "-y", "-loglevel", "warning",
       "-f", "rawvideo", "-vcodec", "rawvideo",
       "-s", "1936x442", "-pix_fmt", "gray", "-r", "30", "-i", "-",
       "-c:v", "ffv1", "-pix_fmt", "gray", str(OUT)]

# Variants, to isolate which argument is responsible.
VARIANTS = {
    "as-built (r=30)": CMD,
    "r=434": CMD[:-2] + ["-r", "434"] + CMD[-2:],
    "with explicit matroska": CMD[:-1] + ["-f", "matroska", str(OUT)],
    "level 1": CMD[:CMD.index("-pix_fmt", 5)] + ["-level", "1",
                                                 "-pix_fmt", "gray", str(OUT)],
}


def main():
    frames = np.ascontiguousarray(np.load(HERE / "real_frames.npy")[:400])
    print(f"{frames.shape[0]} real frames\n")
    for label, cmd in VARIANTS.items():
        if OUT.is_file():
            OUT.unlink()
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        t0 = time.perf_counter()
        try:
            for f in frames:
                p.stdin.write(f.tobytes())
            p.stdin.close()
        except BrokenPipeError:
            print("  (broken pipe while writing)")
        err = p.communicate(timeout=300)[1].decode(errors="replace")[:300]
        dt = time.perf_counter() - t0
        size = OUT.stat().st_size if OUT.is_file() else 0
        nb = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-count_frames", "-show_entries", "stream=nb_read_frames",
             "-of", "csv=p=0", str(OUT)],
            capture_output=True, text=True).stdout.strip() if size else "-"
        print(f"{label:24s} exit={p.returncode} {dt:5.1f}s "
              f"{size / 1048576:7.1f} MB  frames={nb}")
        if err.strip():
            print(f"    stderr: {err.strip()[:200]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
