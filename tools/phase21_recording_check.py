#!/usr/bin/env python3
"""P21/P22/P24 recording check: session layout, two outputs, and the CSV.

Written because the session work shipped with NO automated coverage — it had
been verified by hand exactly once, which is how a real reporting bug survived
(see "counters are read after the drain" below).

Deliberate non-assertion: the CSV is NOT required to have the same number of
rows as the video. The CSV logs at the SOURCE rate and the video is
rate-governed, so they differ by design; the sidecar (raw.frames.csv) is what
joins them. What IS asserted is that every recorded frame maps back to a real
source frame, and that the reported counters match the files on disk.
"""
import csv
import hashlib
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
CLIP = "recordings/test.mkv"
RECORD_SECONDS = 4.0
_failed: list[str] = []


def check(name, cond, info=""):
    if cond:
        print(f"ok: {name}")
    else:
        print(f"FAIL: {name} {info}")
        _failed.append(name)


def req(path, method="GET", body=None, timeout=300):
    data = None if body is None else json.dumps(body).encode()
    r = urllib.request.Request(BASE + path, method=method, data=data,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=timeout) as x:
        return json.loads(x.read().decode() or "{}")


def ensure_source():
    """Make sure a clip is actually playing.

    This exists because a dead source looks exactly like a recorder bug. With no
    frames arriving the savers legitimately write nothing, the counters read
    zero, and a recording that lost nothing is reported as a total loss. It
    cost a full round of misdiagnosis once already.
    """
    st = req("/api/state")
    src = st.get("source") or {}
    if src.get("type") == "video" and st.get("fps_measured", 0) > 0:
        return True
    subprocess.run(["curl", "-sS", "-m", "20", "-X", "POST",
                    f"{BASE}/api/camera/start?filepath={CLIP}"],
                   capture_output=True, timeout=40)
    for _ in range(20):
        time.sleep(0.5)
        st = req("/api/state")
        if st.get("fps_measured", 0) > 0:
            print(f"note: loaded {CLIP} (fps {st['fps_measured']:.1f})")
            return True
    return False


def main():
    if not Path(CLIP).exists():
        print(f"FAIL: {CLIP} is missing")
        sys.exit(1)
    if not ensure_source():
        print("FAIL: no live source; cannot test the recorder against a dead stream")
        sys.exit(1)

    try:
        req("/api/record/stop", "POST")
    except Exception:
        pass
    time.sleep(1.0)

    before = hashlib.md5(Path(CLIP).read_bytes()).hexdigest()

    # Deliberately name the recording after the SOURCE FILE. That is the exact
    # case that used to overwrite the clip being played and freeze the view.
    start = req("/api/record/start", "POST", {
        "save_location": "test.mkv", "fps": 30,
        "encoder_settings": {"encoder": "ffv1", "bit_depth": "8"}})
    session = Path(start["session"])

    check("the recording is a folder", session.is_dir(), str(session))
    check("the folder is named <name>_<timestamp>",
          session.name.startswith("test_") and len(session.name) > len("test_"),
          session.name)

    time.sleep(RECORD_SECONDS)

    st = req("/api/state")
    check("the UI reports recording", st.get("recording") is True)
    check("a backlog is visible while encoding", "record_backlog" in st,
          str(st.get("record_backlog")))

    refused = False
    try:
        req("/api/record/start", "POST", {"save_location": "test.mkv"})
    except urllib.error.HTTPError as e:
        refused = e.code == 409
    check("a second start is refused while recording", refused)

    t0 = time.time()
    stop = req("/api/record/stop", "POST", {})
    drained = time.time() - t0

    check("the source clip is untouched",
          hashlib.md5(Path(CLIP).read_bytes()).hexdigest() == before,
          "the recording overwrote the clip being played")
    check("stop drained the backlog before returning", drained > 0.05, f"{drained:.2f}s")
    check("stop reports a non-zero frame count", (stop.get("frames") or 0) > 0,
          str(stop.get("frames")))

    names = {p.name for p in session.iterdir()}
    for want in ("raw.mkv", "processed.mkv", "data.csv", "manifest.json",
                 "raw.frames.csv", "processed.frames.csv", "data.events.jsonl"):
        check(f"the session contains {want}", want in names, str(sorted(names)))

    # --- the reported counters must agree with the files on disk ---------
    # This is the assertion that would have caught the real bug: record_stop
    # read stats() before stop() drained the spool, so a healthy recording
    # reported fewer frames captured than the file actually held.
    outputs = stop.get("outputs") or {}
    check("both outputs reported", {"raw", "processed"} <= set(outputs), str(list(outputs)))
    for name in ("raw", "processed"):
        o = outputs.get(name) or {}
        sidecar = session / f"{name}.frames.csv"
        rows = (sum(1 for _ in sidecar.open()) - 1) if sidecar.exists() else -1
        check(f"{name}: captured == written",
              o.get("captured") == o.get("written"),
              f"{o.get('captured')} vs {o.get('written')}")
        check(f"{name}: the reported count matches the frame sidecar",
              o.get("written") == rows, f"reported {o.get('written')}, sidecar {rows}")
        check(f"{name}: nothing left queued", (o.get("queued") or 0) == 0,
              str(o.get("queued")))
        check(f"{name}: no frames dropped", (o.get("dropped") or 0) == 0,
              str(o.get("dropped")))

    manifest = json.loads((session / "manifest.json").read_text())
    check("the manifest records the recording as lossless",
          manifest.get("lossless") is True)
    csv_rows = sum(1 for _ in (session / "data.csv").open()) - 1
    check("the manifest's csv_rows matches data.csv",
          manifest.get("csv_rows") == csv_rows,
          f"manifest {manifest.get('csv_rows')}, file {csv_rows}")

    # --- the CSV is the instrument ----------------------------------------
    rows = list(csv.DictReader((session / "data.csv").open()))
    check("the CSV has rows", len(rows) > 0, str(len(rows)))
    src = [int(r["source_frame"]) for r in rows]
    check("source_frame increases monotonically",
          all(b > a for a, b in zip(src, src[1:])), "the CSV is not a strict sequence")
    check("the CSV carries a perf_counter_ns timestamp",
          all(r.get("perf_counter_ns") for r in rows[:5]))

    rec = [int(l.split(",")[1]) for l in
           (session / "raw.frames.csv").read_text().splitlines()[1:]]
    check("every recorded frame maps to a CSV row", set(rec) <= set(src),
          f"{len(set(rec) - set(src))} recorded frames have no CSV row")

    # Times must follow the SOURCE, not the container. The clip is 100 Hz and
    # was recorded at 30 fps, so the median row gap must be near 10 ms. A
    # container-driven clock would give ~33 ms here, which is the bug this
    # catches: the CSV would claim the data was sampled 3.3x slower than it was.
    pc = sorted(int(r["perf_counter_ns"]) for r in rows)
    gaps = sorted(b - a for a, b in zip(pc, pc[1:]))
    med_ms = gaps[len(gaps) // 2] / 1e6 if gaps else 0.0
    print(f"note: median CSV row gap {med_ms:.2f} ms "
          f"({1000 / med_ms:.0f} Hz source, recorded at 30 fps)")
    check("CSV timing follows the source rate, not the container rate",
          0 < med_ms < 16.0,
          f"median gap {med_ms:.2f} ms implies {1000 / max(med_ms, .01):.0f} Hz")

    print(f"\n{'FAILED: ' + ', '.join(_failed) if _failed else 'all P21 recording checks passed'}")
    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()
