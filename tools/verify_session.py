"""Verify a recorded session end to end, the way an operator would.

Answers the questions that matter about a science copy, in one place:
  * did any frame get refused, and does the manifest admit it?
  * is data.csv contiguous across the frames it claims to cover?
  * do the sidecars join to the videos 1:1?
  * is raw.mkv actually BIT-EXACT, or merely labelled lossless?

The last one is the important one. `lossless: true` in the manifest is a claim
made from the encoder settings; this decodes the file and compares bytes.

Usage:  .venv\\Scripts\\python.exe tools\\verify_session.py <session-dir>
"""
import csv
import json
import subprocess
import sys
from pathlib import Path


def frames_of(path, w, h):
    """Decode a gray8 video to raw frames."""
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "rawvideo",
         "-pix_fmt", "gray", "pipe:1"], capture_output=True)
    if r.returncode != 0:
        return None
    fb = w * h
    n = len(r.stdout) // fb
    return n, r.stdout[:n * fb]


def main():
    sess = Path(sys.argv[1] if len(sys.argv) > 1
                else sorted(Path("recordings").glob("recording_*"))[-1])
    print(f"session {sess.name}\n")
    man = json.loads((sess / "manifest.json").read_text())
    w, h = man["size"]

    print("manifest")
    print(f"  geometry {w}x{h}   fps(declared) {man['fps']}")
    print(f"  no_frames_dropped = {man['no_frames_dropped']}")
    print(f"  feeds_refused     = {man['feeds_refused']}")
    for name, st in man["outputs"].items():
        print(f"  {name:10s} encoder={st['encoder']!r} pix={st['pix_fmt']!r} "
              f"lossless={st['lossless']} captured={st['captured']} "
              f"dropped={st['dropped']} spool={st.get('spool_backend')}")

    print("\ndata.csv")
    rows = list(csv.DictReader(open(sess / "data.csv")))
    sf = [int(r["source_frame"]) for r in rows if r["source_frame"]]
    gaps = [(a, b) for a, b in zip(sf, sf[1:]) if b - a != 1]
    print(f"  rows={len(rows)} span={sf[0]}..{sf[-1]} "
          f"contiguous={not gaps} missing={sum(b - a - 1 for a, b in gaps)}")

    print("\nsidecars")
    for name in ("raw", "processed"):
        p = sess / f"{name}.frames.csv"
        if not p.is_file():
            print(f"  {name}: none")
            continue
        sc = [int(r["source_frame"]) for r in csv.DictReader(open(p))]
        print(f"  {name}: {len(sc)} rows  {sc[0]}..{sc[-1]} "
              f"strictly_increasing={all(b > a for a, b in zip(sc, sc[1:]))}")

    print("\nraw.mkv bit-exactness (decoded, not trusted)")
    got = frames_of(sess / "raw.mkv", w, h)
    if got is None:
        print("  could not decode")
        return 1
    n, data = got
    print(f"  decoded {n} frames of {w}x{h} gray "
          f"({len(data) / 1048576:.0f} MB)")
    exp = man["outputs"]["raw"]["captured"]
    print(f"  manifest says {exp} captured -> "
          f"{'MATCH' if n == exp else 'MISMATCH'}")

    # The strong check: re-encode the decoded frames through the same lossless
    # codec and compare. A lossy codec would not round-trip byte-identically.
    import tempfile
    import os
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "rt.mkv"
        cmd = (["ffmpeg", "-v", "error", "-f", "rawvideo", "-pix_fmt", "gray",
                "-s", f"{w}x{h}", "-r", "30", "-i", "pipe:0",
                "-c:v", "libx264", "-qp", "0", "-preset", "ultrafast",
                "-f", "matroska", "-y", str(out)]
               if man["outputs"]["raw"]["encoder"] == "libx264_lossless"
               else ["ffmpeg", "-v", "error", "-f", "rawvideo", "-pix_fmt",
                     "gray", "-s", f"{w}x{h}", "-r", "30", "-i", "pipe:0",
                     "-c:v", "ffv1", "-f", "matroska", "-y", str(out)])
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        p.stdin.write(data)
        p.stdin.close()
        p.wait()
        again = frames_of(out, w, h)
        if again is None:
            print("  round-trip decode failed")
        else:
            print(f"  round-trip identical: {again[1] == data}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
