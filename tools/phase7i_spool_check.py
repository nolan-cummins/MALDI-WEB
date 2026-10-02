#!/usr/bin/env python
"""P7I: the single-file spool must frame frames correctly at BOTH depths.

P7I changed FrameSpool from one file per frame to one appended file, which made
the byte stride load-bearing. The stride was `width * height`, i.e. correct for
8-bit and exactly half the truth for 12-bit -- invisible while every frame had
its own file, fatal once they shared one. ffmpeg's symptom was
"Invalid buffer size, packet size 2354176 < expected frame_size 4708352".

So: round-trip both depths through the real spool, and put the result through a
real ffmpeg encode to prove the container frames correctly too.
"""
import json
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.video import FrameSpool, VideoSaver, frame_bytes  # noqa: E402

_fails = []
H, W = 64, 96


def check(label, ok, info=""):
    print(f"{'ok  ' if ok else 'FAIL'}  {label}" + (f"  [{info}]" if info else ""))
    if not ok:
        _fails.append(label)


def roundtrip(is16, n=25):
    """Write n frames, read them all back, confirm each is byte-identical and in
    order. Anything less and the stream is misframed."""
    rng = np.random.default_rng(9)
    hi = 4095 if is16 else 255
    with tempfile.TemporaryDirectory() as td:
        # P7J: the stride is passed in BYTES, not derived from width*height.
        sp = FrameSpool(Path(td), frame_bytes(W, H, "gray16" if is16 else "gray8"),
                        limit_bytes=0)
        want = [rng.integers(0, hi + 1, (H, W), dtype=np.uint16 if is16 else np.uint8)
                for _ in range(n)]
        for f in want:
            sp.put(f)
        got = []
        stop = threading.Event()

        def drain():
            while not stop.is_set():
                d = sp.get(timeout=0.02)
                if d is None:
                    return
                got.append(d)

        t = threading.Thread(target=drain, daemon=True)
        t.start()
        t.join(timeout=10)
        stop.set()
        sp.close()
        t.join(timeout=2)
        stats = sp.stats()
        sp.clear()
    ok = len(got) == n
    same = ok
    first_bad = None
    for i, g in enumerate(got):
        a = np.frombuffer(g, dtype=np.uint16 if is16 else np.uint8).reshape(H, W)
        if a.shape != want[i].shape or not np.array_equal(a, want[i]):
            same = False
            first_bad = (i, len(g), want[i].shape, a.shape,
                         int((a != want[i]).sum()) if a.shape == want[i].shape else -1)
            break
    if not same:
        print(f"    first mismatch at index {first_bad[0]}: got {first_bad[1]} "
              f"bytes, want shape {first_bad[2]}, got shape {first_bad[3]}, "
              f"{first_bad[4]} elements differ")
    return ok, same, len(got), stats


def encode_roundtrip(is16, n=20):
    """A real VideoSaver + ffmpeg encode, then count what actually decodes."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        s = VideoSaver("raw")
        s.rec_mode = "gray16" if is16 else "gray8"
        ok = s.start(root / "o.mkv", fps=30, width=W, height=H, is_16bit=is16,
                     settings={"encoder": "ffv1", "bit_depth": "source"},
                     spool_dir=root / ".spool", limit_bytes=0)
        if not ok:
            return -1, s.error or "start failed"
        hi = 4095 if is16 else 255
        rng = np.random.default_rng(4)
        for i in range(n):
            s.write_frame(rng.integers(0, hi + 1, (H, W),
                                       dtype=np.uint16 if is16 else np.uint8), i)
        s.stop()
        s.write_sidecars(root)
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
             "-show_entries", "stream=nb_read_frames,pix_fmt", "-of", "json",
             str(root / "o.mkv")], capture_output=True, text=True, timeout=300)
        st = json.loads(p.stdout)["streams"][0] if p.stdout.strip() else {}
        return int(st.get("nb_read_frames", -1)), st.get("pix_fmt", "?")


def main():
    print("=" * 74)
    print("P7I -- spool framing at 8-bit and 12-bit")
    print("=" * 74)
    for is16 in (False, True):
        depth = "12-bit" if is16 else "8-bit"
        ok, same, got, stats = roundtrip(is16)
        check(f"{depth}: the spool returns every frame", ok, f"{got} of 25")
        check(f"{depth}: every frame is byte-identical and in order", same)
        check(f"{depth}: no size mismatch was recorded",
              stats.get("size_mismatch", 0) == 0, str(stats.get("size_mismatch")))

    # A wrong-sized frame must be REFUSED, not written: writing it would shift
    # every later frame and silently corrupt the file.
    with tempfile.TemporaryDirectory() as td:
        sp = FrameSpool(Path(td), frame_bytes(W, H, "gray8"), limit_bytes=0)
        sp.put(np.zeros((H, W), np.uint8))
        bad = sp.put(np.zeros((H, W), np.uint16))       # wrong size for the stride
        st = sp.stats()
        sp.close()
        sp.clear()
    check("a wrong-sized frame is refused rather than misframed", bad is False)
    check("the refusal is counted as a size mismatch",
          st.get("size_mismatch") == 1 and st.get("dropped") == 1, str(st))

    for is16 in (False, True):
        depth = "12-bit" if is16 else "8-bit"
        n, pix = encode_roundtrip(is16)
        check(f"{depth}: a real ffmpeg encode decodes every frame it was given",
              n == 20, f"decoded {n} of 20, pix_fmt {pix}")

    print(f"\n{'FAILED: ' + ', '.join(_fails) if _fails else 'spool framing is correct at both depths'}")
    return 1 if _fails else 0


if __name__ == "__main__":
    sys.exit(main())
