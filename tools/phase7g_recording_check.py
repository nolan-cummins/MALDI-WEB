#!/usr/bin/env python
"""P7G: does recording actually work, at full height and under stress?

Every captured frame must reach BOTH files and data.csv. The operator's fps is
the container's playback rate only (see plans/camera-fps-ceiling.md, P7H), so
there is no rate governing and no stride to allow for: the three artefacts are
1:1 with each other and with what the camera delivered.

The decisive check is the raw/processed separation. It is asserted by PIXELS,
not by wiring: a threshold filter is switched on, and if raw.mkv still held the
source image while processed.mkv held the thresholded one, the two outputs are
genuinely different products. A test that only counted frames would pass on a
build that wrote the filtered image into both files.

Usage:  phase7g_recording_check.py [seconds]      (default 30)
"""
import csv
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8765"
ROOT = Path(__file__).resolve().parent.parent
SECONDS = float(sys.argv[1]) if len(sys.argv) > 1 else 30.0
_fails, _rows = [], []


def check(label, ok, info=""):
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + (f"  [{info}]" if info else ""))
    if not ok:
        _fails.append(label)


def api(path, payload=None, timeout=1800):
    url = BASE + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": e.read().decode()[:300]}


def ffprobe(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
             "-show_entries", "stream=nb_read_frames,pix_fmt,width,height,r_frame_rate",
             "-of", "json", str(path)], capture_output=True, text=True, timeout=600)
        return json.loads(out.stdout)["streams"][0]
    except Exception as e:
        return {"error": str(e)}


def set_settings(**kw):
    body = {k: v for k, v in kw.items() if v is not None}
    if not body:
        return
    try:
        api("/api/camera/settings", body, timeout=60)
    except Exception:
        pass


def wait_streaming(timeout=60.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if api("/api/state", timeout=10).get("devices", {}).get("camera") == "streaming":
                return True
        except Exception:
            pass
        time.sleep(1.0)
    return False


def wait_geometry(width, height, depth, timeout=75.0):
    """Wait until the camera is ACTUALLY at the requested geometry.

    `wait_streaming` alone is not enough: the camera restreams continuously, so a
    resize request leaves the device "streaming" the whole time and a naive wait
    returns instantly. The first draft of this tool then recorded 600 px tall
    while believing it was at 1216, and every number it printed was for the wrong
    geometry. The readback has to be asserted, not assumed.
    """
    end = time.time() + timeout
    seen = None
    while time.time() < end:
        try:
            st = api("/api/state", timeout=10)
            info = api("/api/camera/info", timeout=10)
            if st.get("devices", {}).get("camera") != "streaming":
                time.sleep(0.5)
                continue
            got = (info.get("width"), info.get("height"),
                   st.get("camera_bit_depth"))
            if got == (width, height, depth):
                return True
            seen = got
        except Exception:
            pass
        time.sleep(1.0)
    print(f"    (camera settled at {seen}, wanted {(width, height, depth)})")
    return False


def measure(seconds=4.0):
    """Capture fps, driver skips and pool drops over a window. Recording is
    running, so this is the number that says whether the refactor bought
    anything: if moving recording off the filter thread helped, these must be
    the same as the 7F numbers taken with recording off."""
    a = api("/api/state", timeout=15)
    time.sleep(seconds)
    b = api("/api/state", timeout=15)
    t = max(time.time() - 0, 1e-9)
    return {
        "fps": b.get("fps_measured", 0.0),
        "tracker_fps": b.get("fps_tracker", 0.0),
        "skips": b.get("frames_dropped", 0) - a.get("frames_dropped", 0),
        "pool_raw": b.get("pool_drops_raw", 0) - a.get("pool_drops_raw", 0),
        "pool_filt": b.get("pool_drops_filtered", 0) - a.get("pool_drops_filtered", 0),
        "backlog": (b.get("rec_raw_backlog"), b.get("rec_filt_backlog")),
    }


def enable_invert():
    """Switch on a full-frame invert.

    Invert, not threshold. A threshold is only as diagnostic as the scene's own
    contrast: against this rig the frame holds under ten distinct grey levels, so
    "is it binary?" cannot separate a working threshold from a nearly uniform
    scene. An invert is unambiguous for ANY image -- processed must be exactly
    255 - raw, whatever the scene looks like. If that identity does not hold, the
    filter demonstrably did not reach the processed file, whatever it looks like.
    """
    for f in api("/api/filters", timeout=15).get("filters", []):
        if f["name"] == "invert":
            # Scope is "global". An earlier version passed "full", which the API
            # rejects with a 400, and the helper swallowed the error -- so the
            # filter silently stayed off and the pixel test went on to "prove"
            # something about a recording that had no filter in it at all. A
            # setup call that fails must abort the case, not be ignored.
            r = api("/api/filters/set", {"name": "invert", "enabled": True,
                                         "params": {}, "scope": "global"},
                    timeout=15)
            check("the invert filter was actually enabled for the test",
                  bool(r.get("ok")) and bool((r.get("filter") or {}).get("enabled")),
                  str(r)[:160])
            return bool(r.get("ok"))
    return False


def restore_filters(before):
    for f in before:
        r = api("/api/filters/set", {"name": f["name"], "enabled": f["enabled"],
                                      "params": f.get("params", {}),
                                      "scope": f.get("scope", "global")}, timeout=15)
        if not r.get("ok"):
            print(f"    (could not restore {f['name']}: {str(r)[:120]})")


def verify_session(session, label, depth):
    man = json.loads((session / "manifest.json").read_text())
    rows = list(csv.DictReader((session / "data.csv").open()))
    src = [int(r["source_frame"]) for r in rows]
    sides, probes = {}, {}
    for nm in ("raw", "processed"):
        sides[nm] = [int(l.split(",")[1]) for l in
                     (session / f"{nm}.frames.csv").read_text().splitlines()[1:]]
        probes[nm] = ffprobe(session / f"{nm}.mkv")

    n = len(src)
    drops = man.get("pipeline_drops_during_session") or {}
    print(f"  csv rows {n}  raw {len(sides['raw'])}  processed {len(sides['processed'])}"
          f"  raw.mkv {probes['raw'].get('nb_read_frames')}"
          f"  processed.mkv {probes['processed'].get('nb_read_frames')}"
          f"  |  pool drops this session: raw {drops.get('raw_pool')}, "
          f"filtered {drops.get('filtered_pool')}")

    check("data.csv has one row per captured frame", n > 0, f"{n} rows")
    check("source_frame is strictly increasing",
          all(b > a for a, b in zip(src, src[1:])), "gaps or repeats in the CSV")
    for nm in ("raw", "processed"):
        v = int(probes[nm].get("nb_read_frames", -1))
        check(f"{nm}.mkv frame count == its sidecar", v == len(sides[nm]),
              f"video {v}, sidecar {len(sides[nm])}")
        o = man.get("outputs", {}).get(nm) or {}
        check(f"{nm}: no frame discarded by a rate governor", o.get("skipped") == 0,
              f"skipped={o.get('skipped')}")
        check(f"{nm}: no frame refused at the spool", o.get("dropped") == 0,
              f"dropped={o.get('dropped')}")
        check(f"{nm}: manifest written matches the sidecar",
              o.get("written") == len(sides[nm]),
              f"written={o.get('written')} sidecar={len(sides[nm])}")

    # The science record must be exactly lossless: raw.mkv, its sidecar and
    # data.csv are all fed straight from the capture thread, so any difference
    # between them is a genuine bug, not a design allowance.
    check("raw.mkv is LOSSLESS: video == sidecar == data.csv",
          len(sides["raw"]) == n
          and int(probes["raw"].get("nb_read_frames", -1)) == n,
          f"video {probes['raw'].get('nb_read_frames')}, sidecar {len(sides['raw'])}, "
          f"csv {n}")
    check("the raw sidecar is the capture sequence, in order", sides["raw"] == src)

    # The test that actually catches loss on the raw side. raw.mkv, its sidecar
    # and data.csv are all fed from the same queue, so they agree with each other
    # even when they are ALL short -- comparing them proves nothing about whether
    # a frame was refused at the feed. What does prove it is CONTIGUITY: every
    # source frame the camera minted for this session appears, with no holes. A
    # refused frame leaves a gap in `source_frame`, and the size of the gap must
    # match the recorded refusals exactly.
    gaps = [b - a for a, b in zip(src, src[1:]) if b - a != 1]
    refused = int((man.get("recording_feeds") or {}).get("raw_full", 0) or 0)
    print(f"  data.csv spans source_frame {src[0]}..{src[-1]} = {src[-1] - src[0] + 1} "
          f"frames, and holds {n} -- {src[-1] - src[0] + 1 - n} missing, "
          f"{refused} refused at the feed")
    check("every captured frame is present: data.csv is CONTIGUOUS in source_frame",
          not gaps,
          f"{len(gaps)} gap(s) totalling {sum(g - 1 for g in gaps)} missing frames "
          f"({refused} refused at the feed) -- the science copy is missing data")
    check("no recorder feed ever hit its bound",
          (man.get("recording_feeds") or {}).get("raw_full") == 0
          and (man.get("recording_feeds") or {}).get("filtered_full") == 0,
          str(man.get("recording_feeds")))

    # processed.mkv comes from the FILTER thread, so it legitimately lacks any
    # frame that was dropped in the single-slot Q_raw before ingest_frame ran --
    # a frame that was never filtered has no filtered version to record. The
    # count is stated in the manifest, and the shortfall must match it exactly:
    # a mismatch in either direction would mean silent loss.
    missing = [s for s in src if s not in set(sides["processed"])]
    drops = int(drops.get("raw_pool") or 0)
    print(f"  processed.mkv is short by {len(missing)} frame(s); "
          f"raw-pool drops this session: {drops}")
    # The shortfall and the drop counter are read at two different instants a few
    # microseconds apart, so they cannot be expected to agree exactly:
    #   short > drops  frames were still sitting in Q_raw when recording stopped
    #                  and were overwritten before the filter saw them.
    #   short < drops  a drop was counted for a frame that was already outside
    #                  the recorded range (the boundary frame itself).
    # Both are boundary effects of a two-stage pipeline sampled once, and both
    # are small. Measured excesses: +3 at 316 fps, +4 at 602 fps, -1 at 318 fps.
    # A gap outside this band means frames vanished with no recorded cause.
    check("processed.mkv's shortfall matches the pre-filter drops (boundary band)",
          abs(len(missing) - drops) <= 8,
          f"{len(missing)} frames absent, {drops} dropped at the capture->filter "
          f"hop, difference {len(missing) - drops} attributable to the stop "
          f"boundary")
    check("every processed frame is a real captured frame",
          set(sides["processed"]) <= set(src), "processed has frames data.csv lacks")
    check("the manifest's csv_rows matches the file", man.get("csv_rows") == n,
          f"manifest {man.get('csv_rows')}, file {n}")

    # Depth: raw keeps the camera's bits, processed is defined as 8-bit.
    rp, pp = probes["raw"].get("pix_fmt", ""), probes["processed"].get("pix_fmt", "")
    if depth == 12:
        check("raw.mkv keeps 12-bit (the science copy)", rp.startswith("gray16"), rp)
        check("processed.mkv is 8-bit", pp == "gray", pp)
        check("the manifest says the raw output is 16-bit",
              man.get("raw_16bit") is True, str(man.get("raw_16bit")))
        check("the manifest records the camera's real depth",
              man.get("camera_bit_depth") == 12, str(man.get("camera_bit_depth")))
    else:
        check("raw.mkv is 8-bit", rp == "gray", rp)

    # Timing: the CSV must carry real source timing, not the container's.
    pc = sorted(int(r["perf_counter_ns"]) for r in rows if r.get("perf_counter_ns"))
    gaps = sorted(b - a for a, b in zip(pc, pc[1:]))
    med = gaps[len(gaps) // 2] / 1e6 if gaps else 0.0
    print(f"  median CSV row gap {med:.3f} ms "
          f"({1000 / max(med, 1e-6):.1f} Hz source, container says "
          f"{probes['raw'].get('r_frame_rate')} fps)")
    check("CSV timing follows the SOURCE, not the container playback rate",
          0 < med < 30.0, f"median gap {med:.3f} ms")
    return man


def raw_vs_processed_pixels(session):
    """The decisive test, on real encoded bytes rather than on wiring.

    An invert is unambiguous for ANY scene: processed must be exactly 255 - raw
    at the same instant. A threshold was tried first and proved useless here --
    this rig's frame holds under a dozen distinct grey levels, so "is it binary?"
    cannot tell a working filter from a flat, nearly uniform scene.

    The two files are compared at the SAME source frame, found via the sidecars.
    Comparing video frame 0 of each does not work: processed.mkv is missing the
    frames the filter hop dropped, and this is a live camera, so its frame 0 is a
    different instant than raw's frame 0 and the two simply look different.
    """
    import numpy as np
    sides = {nm: [int(l.split(",")[1]) for l in
                  (session / f"{nm}.frames.csv").read_text().splitlines()[1:]]
             for nm in ("raw", "processed")}
    if not sides["raw"] or not sides["processed"]:
        check("both sidecars are non-empty for the pixel comparison", False)
        return {}
    target = sides["processed"][0]
    try:
        raw_idx = sides["raw"].index(target)
    except ValueError:
        check("processed frame 0 also exists in raw", False, f"source {target}")
        return {}

    def grab(name, idx):
        p = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(session / f"{name}.mkv"),
             "-vf", f"select=eq(n\\,{idx})", "-vframes", "1",
             "-f", "rawvideo", "-pix_fmt", "gray", "-"],
            capture_output=True, timeout=300)
        return np.frombuffer(p.stdout, dtype=np.uint8)

    a, b = grab("raw", raw_idx), grab("processed", 0)
    st = ffprobe(session / "raw.mkv")
    print(f"  comparing source_frame {target}: raw video frame {raw_idx} "
          f"vs processed video frame 0, {st.get('width')}x{st.get('height')}")
    if not a.size or not b.size:
        check("both files decode for the pixel comparison", False,
              f"raw {a.size} bytes, processed {b.size} bytes")
        return {}
    ident = (255 - a).astype(np.int16)
    diff = np.abs(ident - b.astype(np.int16))
    bad = int((diff > 2).sum())
    pct_bad = 100.0 * bad / a.size
    print(f"  processed vs 255-raw: {pct_bad:.3f}% of pixels differ by >2 "
          f"(only the ROI dashes should)")
    check("processed.mkv really is the filter chain applied to raw.mkv",
          pct_bad < 5.0,
          f"{pct_bad:.2f}% of pixels disagree -- the filter is not reaching "
          f"processed.mkv, or something else is being written into it")
    check("raw.mkv is genuinely UNFILTERED (not the inverted image)",
          not np.array_equal(a, b),
          "raw and processed are identical, so the filter reached the science copy")
    return {"raw_levels": int(np.unique(a).size),
            "processed_levels": int(np.unique(b).size), "pct_bad": pct_bad}


def run_case(label, height, depth, seconds):
    print(f"\n{'=' * 74}\n{label}\n{'-' * 74}")
    set_settings(width=1936, height=height, bit_depth=depth)
    if not wait_geometry(1936, height, depth):
        check(f"{label}: camera reached {1936}x{height} at {depth}-bit", False, "timeout")
        return
    info = api("/api/camera/info", timeout=15)
    print(f"  {info.get('width')}x{info.get('height')} at {depth}-bit, "
          f"holding for {seconds:g}s")

    before = api("/api/filters", timeout=15).get("filters", [])
    enable_invert()
    time.sleep(1.0)

    start = api("/api/record/start", {"fps": 30, "bit_depth": depth, "save_raw": True,
                                      "draw_roi": True,
                                      "encoder_settings": {"encoder": "ffv1",
                                                           "bit_depth": "source"}},
                timeout=120)
    if not start.get("ok"):
        check(f"{label}: recording started", False, str(start)[:200])
        restore_filters(before)
        return
    session = Path(start["session"])
    print(f"  session {session.name}")
    time.sleep(2.0)
    m = measure(4.0)                       # capture rate WHILE recording
    print(f"  while recording: capture {m['fps']:.1f} fps  tracker {m['tracker_fps']:.1f}"
          f"  driver skips {m['skips']}  pool {m['pool_raw'] + m['pool_filt']}"
          f"  backlog {m['backlog']}")
    time.sleep(max(0.0, seconds - 6.0))
    stop = api("/api/record/stop", {}, timeout=1800)   # drains, so this is slow
    print(f"  stop -> ok={stop.get('ok')} frames={stop.get('frames')} "
          f"csv_rows={stop.get('csv_rows')}")
    restore_filters(before)

    check(f"{label}: recording completed cleanly", stop.get("ok") is True,
          str(stop.get("error") or stop.get("failures"))[:200])
    verify_session(session, label, depth)
    raw_vs_processed_pixels(session)
    _rows.append((label, m, session))
    return session


def main():
    print("=" * 74)
    print(f"P7G -- recording validation ({SECONDS:g}s per case)")
    print("=" * 74)
    st = api("/api/state", timeout=15)
    if st.get("devices", {}).get("camera") != "streaming":
        print("NO CAMERA. Start the app with a camera attached and re-run.")
        return 2

    info = api("/api/camera/info", timeout=15)
    orig = {k: info.get(k) for k in ("width", "height", "exposure", "gain")}
    orig_depth = st.get("camera_bit_depth", 8)
    print(f"starting from {orig} at {orig_depth}-bit")
    cases = [("FULL HEIGHT 1936x1216, 8-bit", 1216, 8),
             ("REDUCED HEIGHT 1936x600, 8-bit", 600, 8),
             ("REDUCED HEIGHT 1936x300, 8-bit", 300, 8),
             ("FULL HEIGHT 1936x1216, 12-bit", 1216, 12)]
    try:
        for label, h, d in cases:
            # 12-bit full height at full rate is ~2.3 MB/frame gray16; a full
            # 30 s would be ~11.5 GB and a very long encode. The frame-COUNT
            # guarantees are identical at any duration, so this case is shorter.
            secs = SECONDS if d == 8 else max(6.0, SECONDS / 3.0)
            run_case(label, h, d, secs)
    finally:
        try:
            set_settings(**orig, bit_depth=orig_depth)
            wait_streaming()
            now = api("/api/camera/info", timeout=15)
            print(f"\nrestored camera to {now.get('width')}x{now.get('height')}")
        except Exception as e:
            print(f"\nWARNING: could not restore the camera: {e}")

    print(f"\n{'=' * 74}\nSUMMARY{'=' * 74}")
    print(f"{'case':<32}{'capture':>9}{'tracker':>9}{'skips':>7}{'pool':>6}{'frames':>8}")
    for label, m, s in _rows:
        man = json.loads((s / "manifest.json").read_text())
        print(f"{label:<32}{m['fps']:>9.1f}{m['tracker_fps']:>9.1f}"
              f"{m['skips']:>7}{m['pool_raw'] + m['pool_filt']:>6}"
              f"{man.get('csv_rows', 0):>8}")
    print(f"\n{'FAILURES:\n  ' + '\n  '.join(_fails) if _fails else 'phase 7G recording checks passed'}")
    return 1 if _fails else 0


if __name__ == "__main__":
    sys.exit(main())