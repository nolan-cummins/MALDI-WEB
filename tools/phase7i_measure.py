#!/usr/bin/env python
"""P7I Phase A -- attribute the recording ceiling. Changes nothing.

Two questions, and they need different instruments:

  A4: what does ONE frame of recording work actually cost? Broken down per
      component, isolated and then under contention. The current spool is
      benchmarked against the single-appended-file alternative, so the size of
      the B1 prize is known BEFORE B1 is written rather than after.

  A6: how fast can this disk sustain a write? Because the ceiling turned out to
      be frames-per-second rather than bytes-per-second, a raw MB/s figure is
      context, not the answer.

Run with no server for A4/A6; with the server up it also does A1/A2/A3/A5.
"""
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.video import FrameSpool, VideoSaver, frame_bytes  # noqa: E402
from app.state import state, state_lock               # noqa: E402
from app.datalogger import DataLogger                 # noqa: E402
from app.filters import as_gray                       # noqa: E402
from app import main as M                              # noqa: E402

W, H = 1936, 600          # the geometry where 7G first lost frames (326 fps)
N = 200


def ms(fn, n=N):
    fn()                                    # warm
    t = time.perf_counter()
    for _ in range(n):
        fn()
    return (time.perf_counter() - t) / n * 1000.0


def fps_of(v):
    return 1000.0 / v if v > 0 else float("inf")


# ── A4: the per-frame cost of each piece of recording work ───────────
def a4_components():
    print("=" * 74)
    print("A4 -- per-frame cost of one turn of recording work")
    print(f"     {W}x{H} 8-bit, {N} iterations each")
    print("=" * 74)
    rng = np.random.default_rng(3)
    frame = rng.integers(0, 256, (H, W), dtype=np.uint8)

    # -- the current spool: ONE growing file (post-B1) --------------------
    with tempfile.TemporaryDirectory() as td:
        sp = FrameSpool(Path(td), frame_bytes(W, H, "gray8"), limit_bytes=0)
        cur = ms(lambda: sp.put(frame))
        size = sp.path.stat().st_size
        files = len(list(Path(td).iterdir()))
        # The spool holds an append and a read handle for its lifetime, so it
        # must be cleared before the temp dir can be removed on Windows.
        sp.clear()
    print(f"  FrameSpool.put (one growing file)     {cur:7.3f} ms"
          f"   -> {fps_of(cur):6.0f} fps ceiling")
    print(f"      {size / 1048576:.0f} MB in {files} file(s) on disk")

    # -- what the OLD one-file-per-frame spool cost, for the record --------
    d_counter = [0]
    with tempfile.TemporaryDirectory() as td:
        dd = Path(td)

        def old_style():
            with open(dd / f"f{d_counter[0]:09d}.raw", "wb") as fh:
                fh.write(frame.tobytes())
            d_counter[0] += 1
        old = ms(old_style, n=100)
    print(f"  (old one-file-per-frame, for ref)     {old:7.3f} ms"
          f"   -> {fps_of(old):6.0f} fps ceiling")
    print(f"  >>> B1 saved {old - cur:.3f} ms/frame "
          f"({100 * (old - cur) / old:.0f}% of the spool cost)")

    # -- a bare append, with no spool object at all ------------------------
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "spool.raw"
        fh = p.open("wb")
        buf = memoryview(frame)
        alt = ms(lambda: fh.write(buf))
        fh.close()
    print(f"  bare append (no spool object)         {alt:7.3f} ms"
          f"   -> {fps_of(alt):6.0f} fps ceiling")

    # -- the other pieces ------------------------------------------------
    # P7J: this used to time _roi_overlay, which drew a dashed white box into a
    # grey copy. The processed output is now a BGR canvas with the ROI and every
    # tracker on it, so this times the real composition -- which additionally
    # pays a GRAY2BGR inflate, three bytes per pixel instead of one.
    if not M._histogram_roi:
        M._histogram_roi = (100, 60, 900, 400)
    ov = ms(lambda: M._compose_processed_bgr(frame))
    print(f"  _compose_processed_bgr (ROI + gates)   {ov:7.3f} ms"
          f"   -> {fps_of(ov):6.0f} fps ceiling")

    g = ms(lambda: as_gray(frame))
    print(f"  as_gray                               {g:7.3f} ms"
          f"   -> {fps_of(g):6.0f} fps ceiling")

    with tempfile.TemporaryDirectory() as td:
        lg = DataLogger(str(Path(td) / "d.csv"), M._stage, M._filter_pipeline,
                        M._tracker_engine, state, state_lock)
        ntr = len(M._tracker_engine.trackers)
        d = ms(lambda: lg.on_frame(frame, source_frame=1), n=300)
        lg.close({})
    print(f"  datalogger.on_frame ({ntr} trackers)     {d:7.3f} ms"
          f"   -> {fps_of(d):6.0f} fps ceiling")

    total = cur + ov + g + d
    print(f"\n  SUM of the above                      {total:7.3f} ms"
          f"   -> {fps_of(total):6.0f} fps ceiling")
    print(f"  7G lost frames at 326 fps, i.e. a 3.07 ms budget.")
    print(f"  With the single-file spool instead:   {alt + ov + g + d:7.3f} ms"
          f"   -> {fps_of(alt + ov + g + d):6.0f} fps ceiling")
    return {"spool": cur, "single": alt, "overlay": ov, "gray": g, "csv": d}


# ── A6: what can this disk actually sustain? ─────────────────────────
def a6_disk():
    print("\n" + "=" * 74)
    print("A6 -- sustained disk write rate (the spool's medium)")
    print("=" * 74)
    block = np.zeros((H, W), np.uint8)
    buf = memoryview(block)
    mb = block.nbytes / 1048576
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "d.raw"
        for label, count in (("4 s burst", 4000),):
            fh = p.open("wb")
            t = time.perf_counter()
            for _ in range(count):
                fh.write(buf)
            fh.flush()
            os_sync = time.perf_counter() - t
            fh.close()
    total_mb = count * mb
    print(f"  wrote {total_mb:,.0f} MB ({count} x {mb:.1f} MB frames) "
          f"in {os_sync:.2f} s")
    print(f"  sustained write: {total_mb / os_sync:,.0f} MB/s "
          f"-> {total_mb / os_sync / mb:,.0f} frames/s of this size")
    print(f"  (page cache absorbs this; the feeder reading it back and ffmpeg")
    print(f"   writing the container roughly triples real traffic)")
    return total_mb / os_sync


# ── A1/A2/A3: the live picture, recording on vs off ──────────────────
def live(heights=(600, 300), seconds=8):
    import json
    import urllib.request
    B = "http://127.0.0.1:8765"

    def api(path, payload=None, timeout=900):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(B + path, data=data,
                                     headers={"Content-Type": "application/json"},
                                     method="POST" if data else "GET")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())

    def wait_geom(w, h, d=8, timeout=75):
        end = time.time() + timeout
        while time.time() < end:
            st = api("/api/state", timeout=10)
            if st.get("devices", {}).get("camera") == "streaming" \
                    and st.get("camera_bit_depth") == d:
                i = api("/api/camera/info", timeout=10)
                if (i.get("width"), i.get("height")) == (w, h):
                    return True
            time.sleep(1.0)
        return False

    for h in heights:
        print("\n" + "=" * 74)
        print(f"A1/A2/A3 -- 1936x{h} 8-bit")
        print("=" * 74)
        api("/api/camera/settings", {"width": 1936, "height": h, "bit_depth": 8},
            timeout=60)
        wait_geom(1936, h)

        # A1: recording OFF -- the camera's own ceiling here.
        time.sleep(3.0)
        api("/api/state", timeout=10)
        time.sleep(3.0)
        off = api("/api/state", timeout=10)
        cam = off.get("fps_measured", 0.0)
        print(f"  A1  recording OFF : camera {cam:.1f} fps  "
              f"(this is the number recording must not reduce)")

        # A2/A3: recording ON, and what the recording thread actually costs.
        api("/api/filters/set", {"name": "invert", "enabled": False,
                                  "params": {}, "scope": "global"}, timeout=15)
        st = api("/api/record/start",
                 {"fps": 30, "bit_depth": 8, "save_raw": True, "draw_roi": True,
                  "encoder_settings": {"encoder": "ffv1", "bit_depth": "source"}},
                 timeout=120)
        if not st.get("ok"):
            print(f"  could not start: {str(st)[:160]}")
            continue
        time.sleep(2.0)
        on0 = api("/api/state", timeout=10)
        time.sleep(4.0)
        on1 = api("/api/state", timeout=10)
        on = on1.get("fps_measured", 0.0)
        refused = ((on1.get("rec_raw_full", 0) or 0)
                   + (on1.get("rec_filt_full", 0) or 0))
        print(f"  A2  recording ON  : camera {on:.1f} fps  "
              f"({100 * on / cam if cam else 0:.0f}% of ceiling), "
              f"{refused} frames refused in 4 s")
        print(f"      feed backlog  raw {on1.get('rec_raw_backlog')} frames / "
              f"{on1.get('rec_raw_backlog_mb')} MB, "
              f"filtered {on1.get('rec_filt_backlog')} / "
              f"{on1.get('rec_filt_backlog_mb')} MB")

        t = api("/api/timings", timeout=15)
        # groups -> {GroupName: {rowName: {ms, last, max, n, live}}}
        rows = {f"{g}/{k}": v.get("ms")
                for g, d in (t.get("groups") or {}).items()
                for k, v in d.items() if isinstance(v, dict)}
        budget = 1000.0 / on if on else 0.0
        print(f"      budget at {on:.0f} fps is {budget:.2f} ms/frame")
        for key in ("Recording/raw_spool", "Recording/proc_spool",
                    "Filters/ingest_total", "Total/filter_total",
                    "Total/track_total"):
            v = rows.get(key)
            if v is not None:
                flag = "  <<< OVER HALF THE BUDGET" if v > budget * 0.5 else ""
                print(f"      A3 {key:<26} {v:6.3f} ms{flag}")
        api("/api/record/stop", {}, timeout=1800)


def main():
    a4_components()
    a6_disk()
    if "--live" in sys.argv:
        live()
    else:
        print("\nPhase A4/A6 complete. Re-run with --live (server up) for A1/A2/A3.")


if __name__ == "__main__":
    main()
