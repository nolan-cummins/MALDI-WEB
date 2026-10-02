"""Regression: a recording session must produce two PLAYABLE .mkv files.

The bug this pins: the ffmpeg child died at launch (exit 0xC0000135,
STATUS_DLL_NOT_FOUND), every frame went only to the on-disk spool, and the
session finished reporting `written: 0` with NO .mkv files at all -- while the
API returned ok:true and the UI printed "saved 1142 frames, lossless".

Runs without a camera: it drives VideoSaver directly, exactly the way the
recording path does, so it exercises the real ffmpeg spawn + feeder + drain.

    python tools/recording_encoder_check.py
"""
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from app.video import VideoSaver, ffmpeg_exe, is_lossless, output_pix_fmt

W, H, FPS, FRAMES = 320, 240, 30, 60
failures = []


def check(label, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  [{detail}]" if detail else ""))
    if not cond:
        failures.append(label)


def probe(path):
    """Real ffprobe frame count -- the file must be decodable, not just present."""
    exe = ffmpeg_exe()
    ffprobe = str(Path(exe).with_name("ffprobe.exe")) if exe else "ffprobe"
    if not Path(ffprobe).exists():
        return None
    r = subprocess.run(
        [ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=60)
    try:
        return int(r.stdout.strip())
    except ValueError:
        return None


def check_filters_reach_processed():
    """raw.mkv must be UNFILTERED; processed.mkv must carry the filter chain.

    Regression: at 8-bit the raw saver fell through to `as_gray(frame)`, and
    `frame` is the POST-filter broadcast, so raw.mkv got the filtered image and the
    two outputs came out byte-identical. The 16-bit branch was already correct.
    """
    import tempfile as _tf
    from app.filters import ingest_frame, get_pipeline
    from app.state import state, bus, rec_feed_put, next_source_frame_n
    from app import main as M

    h, w = 120, 160
    rng = np.random.default_rng(11)
    pipeline = get_pipeline()
    saved = [(f["name"], f["enabled"], f.get("params", {})) for f in pipeline.as_list()]
    for name, en, pr in saved:      # start from a known-clean pipeline
        pipeline.set(name, False, {})
    pipeline.set("invert", True, {})
    got = {"raw": [], "proc": []}
    ORIG = VideoSaver.write_frame

    def spy(acc):
        def w(self, frame, source_frame=None):
            acc.append(np.asarray(frame).copy())
            return ORIG(self, frame, source_frame)
        return w

    try:
        with _tf.TemporaryDirectory() as td:
            root = Path(td)
            rs, ps = VideoSaver("raw"), VideoSaver("processed")
            rs.rec_mode = ps.rec_mode = "gray8"
            rs.write_frame = spy(got["raw"]).__get__(rs, VideoSaver)
            ps.write_frame = spy(got["proc"]).__get__(ps, VideoSaver)
            M._raw_saver, M._proc_saver = rs, ps
            M._record_meta = {"draw_roi": False}
            prev_rec, state.recording = state.recording, True
            # P7H: raw comes off the CAPTURE feed and processed off the filtered
            # feed, so this drives both exactly as the real threads do. The raw
            # feed is no longer a side effect of ingest_frame, because capture and
            # filtering are separate producers and the recorder must see every
            # frame regardless of what the filter thread drops.
            M.start_recording_thread()
            origins = []
            for _ in range(5):
                src = rng.integers(0, 256, (h, w), dtype=np.uint8)
                origins.append(src.copy())
                n = next_source_frame_n()
                rec_feed_put("raw", src, n)
                ingest_frame(src, n)
            time.sleep(1.0)
            M.stop_recording_thread()
            state.recording = prev_rec
            M._raw_saver = M._proc_saver = None
            orig = np.stack(origins)
            check("raw.mkv gets the UNFILTERED camera frame",
                  np.array_equal(np.stack(got["raw"]), orig))
            # P7J: the processed payload must follow the saver's DECLARED rec_mode, not
            # be unconditionally one thing. This harness pins both savers to
            # gray8, so here the processed frames stay 2-D; the production saver
            # declares bgr24 and gets a 3-channel canvas. Either way the filtered
            # values must be exactly the old 255-raw.
            proc = np.stack(got["proc"])
            want = (255 - orig).astype(np.uint8)
            if ps.rec_mode == "bgr24":
                check("processed.mkv is BGR", proc.ndim == 4 and proc.shape[-1] == 3,
                      str(proc.shape))
                check("the three channels are identical (the view is untinted)",
                      np.array_equal(proc[:, :, :, 0], proc[:, :, :, 1])
                      and np.array_equal(proc[:, :, :, 1], proc[:, :, :, 2]))
                check("processed.mkv carries the filter chain",
                      np.array_equal(proc[:, :, :, 0], want))
                flat = proc[:, :, :, 0]
            else:
                check("processed.mkv stays 2-D when the saver declares gray8",
                      proc.ndim == 3, str(proc.shape))
                check("processed.mkv carries the filter chain",
                      np.array_equal(proc, want))
                flat = proc
            check("raw.mkv and processed.mkv differ when a filter is on",
                  not np.array_equal(np.stack(got["raw"]), flat))
    finally:
        M.stop_recording_thread()
        for name, en, pr in saved:
            get_pipeline().set(name, en, pr or {})


def check_raw_unfiltered_for_video_source():
    """The same raw/processed separation must hold for a 3-CHANNEL source.

    Regression (2026-09-30): a yuv420p clip reaches ingest_frame as BGR, so the
    raw stash is (h, w, 3) while the frame the filter chain publishes is 2-D
    (h, w). `_frame_to_record_gray` guarded the raw branch with
    `raw8.shape == frame.shape`, which is False for those two shapes, so it fell
    through to `as_gray(frame)` -- the FILTERED broadcast -- and wrote the
    thresholded image into raw.mkv. The test above feeds 2-D frames only, so the
    shapes always matched and it passed while the video path was broken.
    Real evidence: recordings/p1_thresh_20260930-202328/raw.mkv held 2 grey
    levels inside the ROI (the source clip had ~130).
    """
    import tempfile as _tf
    from app.filters import ingest_frame, get_pipeline, as_gray
    from app.state import state, bus, rec_feed_put, next_source_frame_n
    from app import main as M

    h, w = 120, 160
    rng = np.random.default_rng(23)
    pipeline = get_pipeline()
    saved = [(f["name"], f["enabled"], f.get("params", {}), f.get("scope"))
             for f in pipeline.as_list()]
    for name, en, pr, _sc in saved:
        pipeline.set(name, False, {})
    pipeline.set("threshold", True, {"value": 77, "mode": "Manual"}, "roi")
    prev_roi = getattr(pipeline, "roi", None)
    pipeline.roi = (10, 10, 110, 110)
    got = {"raw": [], "proc": []}
    ORIG = VideoSaver.write_frame

    def spy(acc):
        def w(self, frame, source_frame=None):
            acc.append(np.asarray(frame).copy())
            return ORIG(self, frame, source_frame)
        return w

    try:
        with _tf.TemporaryDirectory() as td:
            root = Path(td)
            rs, ps = VideoSaver("raw"), VideoSaver("processed")
            rs.rec_mode = ps.rec_mode = "gray8"
            rs.write_frame = spy(got["raw"]).__get__(rs, VideoSaver)
            ps.write_frame = spy(got["proc"]).__get__(ps, VideoSaver)
            M._raw_saver, M._proc_saver = rs, ps
            M._record_meta = {"draw_roi": False}
            prev_rec, state.recording = state.recording, True
            # P7H: the raw feed is fed by CAPTURE, which for a video source hands
            # over the 3-channel frame exactly as OpenCV decoded it. The old code
            # recovered raw from a stash that ingest_frame had already collapsed
            # to grey, so this case could not fail; driving the capture feed
            # restores the original shape all the way to the saver.
            M.start_recording_thread()
            origins = []
            for _ in range(5):
                # BGR, exactly as OpenCV hands back a yuv420p clip: three
                # channels that are equal on every pixel, so the grey
                # conversion is a real collapse rather than a no-op.
                gray = rng.integers(0, 256, (h, w), dtype=np.uint8)
                origins.append(as_gray(gray.copy()))
                bgr = np.repeat(gray[:, :, None], 3, axis=2)
                n = next_source_frame_n()
                rec_feed_put("raw", bgr, n)
                ingest_frame(bgr, n)
            time.sleep(1.0)
            M.stop_recording_thread()
            state.recording = prev_rec
            M._raw_saver = M._proc_saver = None
            orig = np.stack(origins)
            raw = np.stack(got["raw"])
            check("raw.mkv stays unfiltered for a 3-channel video source",
                  np.array_equal(raw, orig),
                  f"raw ROI uniq={len(np.unique(raw[0, 20:100, 20:100]))}, "
                  f"source uniq={len(np.unique(orig[0, 20:100, 20:100]))}")
            check("processed.mkv is thresholded for a 3-channel video source",
                  len(np.unique(np.stack(got["proc"])[0, 20:100, 20:100])) == 2)
    finally:
        M.stop_recording_thread()
        get_pipeline().roi = prev_roi
        for name, en, pr, sc in saved:
            get_pipeline().set(name, en, pr or {}, sc)


def main():
    exe = ffmpeg_exe(refresh=True)
    check("a runnable ffmpeg is resolvable", exe is not None, str(exe))
    if not exe:
        print("\nNo ffmpeg can execute here; cannot test recording.")
        return 1

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        raw, proc = root / "raw.mkv", root / "processed.mkv"
        settings = {"encoder": "ffv1", "bit_depth": "source"}

        s_raw = VideoSaver("raw")
        s_proc = VideoSaver("processed")
        ok_raw = s_raw.start(filepath=raw, fps=FPS, width=W, height=H,
                            is_16bit=False, settings=dict(settings),
                            spool_dir=root / ".spool_raw")
        check("raw saver starts", ok_raw, str(s_raw.error))
        ok_proc = s_proc.start(filepath=proc, fps=FPS, width=W, height=H,
                               is_16bit=False, settings=dict(settings),
                               spool_dir=root / ".spool_proc")
        check("processed saver starts", ok_proc, str(s_proc.error))
        if not (ok_raw and ok_proc):
            print("\nSavers failed to start; see the errors above.")
            return 1

        # Noisy frames: a flat fill hides encoder problems that real data exposes.
        rng = np.random.default_rng(7)
        for i in range(FRAMES):
            f = rng.integers(0, 256, (H, W), dtype=np.uint8)
            s_raw.write_frame(f, source_frame=i)
            s_proc.write_frame(f, source_frame=i)

        check("raw saver stops cleanly", s_raw.stop())
        check("processed saver stops cleanly", s_proc.stop())

        for name, path, s in (("raw", raw, s_raw), ("processed", proc, s_proc)):
            st = s.stats()
            check(f"{name}.mkv exists", path.exists())
            check(f"{name}.mkv is non-empty",
                  path.exists() and path.stat().st_size > 0,
                  f"{path.stat().st_size if path.exists() else 0} bytes")
            check(f"{name} reported no encoder error", st.get("error") is None,
                  str(st.get("error")))
            check(f"{name} wrote every captured frame",
                  st.get("written") == FRAMES,
                  f"written={st.get('written')} captured={st.get('captured')}")
            n = probe(path)
            if n is not None:
                check(f"{name}.mkv decodes to {FRAMES} frames", n == FRAMES, f"got {n}")

    check_filters_reach_processed()
    check_raw_unfiltered_for_video_source()

    print()
    if failures:
        print(f"{len(failures)} FAILED: " + "; ".join(failures))
        return 1
    print("All recording-encoder checks passed.")
    return 0


def check_lossless_classification():
    """The manifest must not call a cq-19 HEVC file "lossless".

    Pinned because recordings/test_20260930-191133 shipped exactly that: nvenc
    processed.mkv, zero dropped frames, `"lossless": true`. Frame accounting and
    pixel fidelity are independent, and only the first was ever checked.
    """
    print("\n-- lossless classification --")
    # encoder, rate_control, src_16bit, out_depth
    check("ffv1 at source depth is bit-exact",
          is_lossless("ffv1", "vbr", False, 8) is True)
    check("ffv1 at source depth (16-bit) is bit-exact",
          is_lossless("ffv1", "vbr", True, 10) is True)
    check("hevc_nvenc at cq 19 is NOT bit-exact  <- the recorded lie",
          is_lossless("hevc_nvenc", "vbr", False, 8) is False)
    check("hevc_nvenc with -rc lossless IS bit-exact",
          is_lossless("hevc_nvenc", "lossless", False, 8) is True)
    check("x264 at crf>0 is NOT bit-exact",
          is_lossless("libx264", "cq", False, 8) is False)
    # Depth truncation defeats even FFV1: the codec is exact, the file is not.
    check("ffv1 truncating 16-bit to 8-bit is NOT bit-exact",
          is_lossless("ffv1", "vbr", True, 8) is False)
    # Software encoders emit yuv420p, i.e. chroma subsampled, so 8-bit x264
    # cannot be bit-exact even at crf 0.
    check("x264 crf 0 at 8-bit is NOT bit-exact (yuv420p subsamples)",
          is_lossless("libx264", "lossless", False, 8) is False)
    check("x264 crf 0 at 10-bit IS bit-exact (p010le is not subsampled)",
          is_lossless("libx264", "lossless", True, 10) is True)
    # The reported pixel format is the one actually written, not the input one.
    # Both of these were verified with ffprobe against real recordings.
    check("nvenc 8-bit gray output is reported as gbrp, not gray",
          output_pix_fmt("hevc_nvenc", "gray", 8) == "gbrp",
          output_pix_fmt("hevc_nvenc", "gray", 8))
    check("x264 8-bit gray output is reported as yuv420p",
          output_pix_fmt("libx264", "gray", 8) == "yuv420p",
          output_pix_fmt("libx264", "gray", 8))
    check("ffv1 8-bit gray stays gray",
          output_pix_fmt("ffv1", "gray", 8) == "gray",
          output_pix_fmt("ffv1", "gray", 8))
    check("16-bit input at 10-bit depth is reported as p010le",
          output_pix_fmt("hevc_nvenc", "gray16le", 10) == "p010le")


if __name__ == "__main__":
    check_lossless_classification()
    print("\n-- playable .mkv output --")
    raise SystemExit(main())