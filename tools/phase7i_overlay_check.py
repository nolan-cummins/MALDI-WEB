#!/usr/bin/env python
"""P7J: the processed view is composed as BGR with the ROI and trackers drawn on.

P7J replaced the old 8-bit grey + white-dashed-ROI output with a colour canvas,
so this check now verifies the composition rather than a rewrite of the old
loop. What must hold:

  * the output is 3-channel BGR, the right size, and the right dtype
  * where nothing is drawn, the three channels are EQUAL to the source grey --
    the image is not tinted, shifted or rescaled
  * the ROI rectangle actually appears, in the ROI colour
  * a lit gate is green and an idle one is red, PER GATE (a droplet crossing only
    the start gate must not light the end gate)
  * a disabled tracker is drawn in the disabled colour
  * the SOURCE frame is not mutated -- the same array also feeds raw.mkv, and
    drawing into it would corrupt the science copy
  * nothing raises for a ROI or gate at the frame boundary
"""
import sys
import inspect
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import main as M                                    # noqa: E402
from app.trackers import LineGate                           # noqa: E402

_fails = []
H, W = 120, 160


def check(label, ok, info=""):
    print(f"{'ok  ' if ok else 'FAIL'}  {label}" + (f"  [{info}]" if info else ""))
    if not ok:
        _fails.append(label)


def check_stride_agreement():
    """The spool stride and ffmpeg's read stride must be the same number.

    P7J shipped a bug this catches immediately: the spool was sized at 3 bytes
    per pixel for BGR while ffmpeg was told `bgr0` and read 4, so every frame
    was assembled from the wrong offset and the recording became a tiled mosaic.
    Every other signal was healthy -- correct frame count, no dropped frames, no
    ffmpeg error -- because a mis-framed stream is still a valid stream. This is
    the check that would have stopped it.
    """
    from app import video as V
    for mode, depth in (("gray8", False), ("gray16", True), ("bgr24", False)):
        a = V.frame_bytes(1936, 1216, mode)
        b = V.ffmpeg_read_bytes(1936, 1216, V.input_pix_fmt(mode, depth))
        check(f"spool stride == ffmpeg stride for {mode} ({a} B)",
              a == b, f"spool {a} vs ffmpeg {b}")


def check_decoded_pixels():
    """A round trip through a real encode must return the picture that went in.

    Frame counts and exit codes are not enough: they were all correct while the
    picture was scrambled. This encodes one known frame, decodes it back, and
    asks whether the decoded image actually resembles the source -- a
    mean-absolute-error that survives here would mean the stride or the pixel
    format is wrong, whatever the frame count said.
    """
    import subprocess
    import tempfile
    from pathlib import Path
    import cv2
    from app import video as V

    rng = np.random.default_rng(11)
    h, w = 240, 320
    # A smooth gradient with hard-edged overlays, i.e. what a real camera frame
    # looks like. NOT pure random noise: cq-19 is lossy and noise is the one
    # input where a large mean-absolute-error is expected and meaningless. A
    # mis-framed read still shows up as a huge MAE on smooth content, because the
    # edges land in the wrong place, so this still catches the mosaic bug.
    gx = np.linspace(20, 200, w, dtype=np.float32)[None, :]
    gy = np.linspace(0, 90, h, dtype=np.float32)[:, None]
    base = np.clip(gx + gy, 0, 255).astype(np.uint8)
    src = cv2.cvtColor(base, cv2.COLOR_GRAY2BGR)
    src += rng.integers(0, 2, src.shape, dtype=np.uint8)      # a little grain
    cv2.line(src, (0, 0), (w - 1, h - 1), (0, 0, 255), 3)
    cv2.rectangle(src, (40, 40), (200, 160), (255, 255, 0), 2)
    with tempfile.TemporaryDirectory() as td:
        out = str(Path(td) / "o.mkv")
        cmd = V.build_command(out, 30, w, h, False, 8,
                              V.default_encoder_settings(), rec_mode="bgr24")
        p = subprocess.run(cmd, input=src.tobytes(), capture_output=True)
        check("the colour encode succeeds", p.returncode == 0,
              p.stderr.decode("utf-8", "replace")[:70])
        dec = cv2.VideoCapture(out)
        ok, got = dec.read()
        dec.release()
        check("the colour file decodes to one frame", bool(ok) and got is not None)
        if ok and got is not None:
            check("and it decodes 3-channel at the right size",
                  got.shape == src.shape, f"{got.shape} vs {src.shape}")
            mae = float(np.abs(got.astype(np.int16) - src.astype(np.int16)).mean())
            check("the decoded picture MATCHES the encoded one (MAE < 3)",
                  mae < 3.0, f"MAE {mae:.2f}")
            check("the overlay colours survive the encode",
                  _colour_present(got, (0, 0, 255)) or _colour_present(got, (255, 255, 0)),
                  "red line or yellow box found")


def _colour_present(img, bgr, tol=60):
    """Is a colour of this hue somewhere in the frame? Hue matters, not the exact
    lossy value, since the processed output is deliberately not bit-exact."""
    t = np.array(bgr, dtype=np.int16)
    d = np.abs(img.astype(np.int16) - t).sum(axis=2)
    return bool((d < tol).any())


def grey():
    rng = np.random.default_rng(5)
    return rng.integers(0, 256, (H, W), dtype=np.uint8)


def colours_present(img):
    """Which of our overlay colours appear at all, by exact match."""
    flat = img.reshape(-1, 3)
    uniq = np.unique(flat, axis=0)
    return {tuple(int(v) for v in u) for u in uniq}


def main():
    check_stride_agreement()
    check_decoded_pixels()
    M._tracker_engine.clear_all()
    src = grey()

    # --- shape, dtype, and an untinted image -----------------------------
    M._histogram_roi = None
    M._tracker_engine.clear_all()
    out = M._compose_processed_bgr(src)
    check("the composed view is 3-channel", out.ndim == 3 and out.shape[2] == 3,
          str(out.shape))
    check("it is the same size as the source", out.shape[:2] == src.shape)
    check("it is 8-bit", out.dtype == np.uint8, str(out.dtype))
    check("with no overlays the channels are equal (no tint, no shift)",
          np.array_equal(out[:, :, 0], out[:, :, 1])
          and np.array_equal(out[:, :, 1], out[:, :, 2]))
    check("and it is the source image", np.array_equal(out[:, :, 0], src))

    # --- the source is never mutated -------------------------------------
    keep = src.copy()
    M._compose_processed_bgr(src)
    check("the source frame is NOT mutated (raw.mkv shares it)",
          np.array_equal(src, keep))

    # --- 12-bit input reduces then inflates ------------------------------
    src16 = (src.astype(np.uint16) << 4)
    o16 = M._compose_processed_bgr(src16)
    check("12-bit input produces an 8-bit BGR view", o16.dtype == np.uint8
          and o16.shape[2] == 3, str(o16.shape))
    check("12-bit values are shifted down, not clipped",
          np.array_equal(o16[:, :, 0], src))

    # --- the ROI rectangle appears, in the ROI colour --------------------
    M._histogram_roi = (10, 10, 100, 80)
    withroi = M._compose_processed_bgr(grey())
    check("the ROI colour appears when an ROI is set",
          M._OV_ROI in colours_present(withroi))
    M._histogram_roi = None
    check("and does not appear when there is no ROI",
          M._OV_ROI not in colours_present(M._compose_processed_bgr(grey())))

    # --- per-gate colour: start lit, end idle ----------------------------
    M._tracker_engine.clear_all()
    from app.trackers import ChannelTracker
    t = ChannelTracker(
        name="T1", type="array",
        start_gate=LineGate(name="Start", point_a=(20, 20), point_b=(20, 60)),
        end_gate=LineGate(name="End", point_a=(120, 20), point_b=(120, 60)))
    M._tracker_engine.add_tracker(t)
    # PHASE 1: these two values must be what PRODUCTION writes, or this check
    # cannot fail. It used to inject `time.monotonic()` and "Start", neither of
    # which the trackers ever produce: trackers.py stamps `time.time()` and sets
    # `_last_edge_gate` to lowercase "start". The check therefore passed against
    # an implementation whose flash could never fire in a real recording --
    # exactly the bug it appeared to cover.
    import time as _t
    t._last_edge_at = _t.time()             # production clock (epoch seconds)
    t._last_edge_gate = "start"             # production tag (lowercase)
    t._last_edge = "rising"
    img = M._compose_processed_bgr(grey())
    seen = colours_present(img)
    check("a lit gate is drawn in the LIT colour", M._OV_LIT in seen)
    check("an idle gate is drawn in the IDLE colour", M._OV_IDLE in seen)
    check("a flash on the start gate does not light the end gate",
          check_gate_colours(img, t), "start=lit end=idle")

    # The flash must EXPIRE. Before the clock fix, `_last_edge_at` compared
    # against a different clock could never age out, so this stayed green
    # forever. A stale pulse must read idle again.
    t._last_edge_at = _t.time() - (M._OV_FLASH_MS / 1000.0) - 0.05
    check("an EXPIRED flash returns the gate to idle",
          not check_gate_colours(M._compose_processed_bgr(grey()), t),
          "pulse older than the flash window still drew lit")

    # --- disabled trackers are drawn grey --------------------------------
    t.enabled = False
    seen_off = colours_present(M._compose_processed_bgr(grey()))
    check("a disabled tracker is drawn in the DISABLED colour",
          M._OV_DISABLED in seen_off)
    t.enabled = True

    # --- boundaries must not raise ---------------------------------------
    ok = True
    for roi in ((0, 0, W - 1, H - 1), (0, 0, 0, 0), (W, H, W + 5, H + 5)):
        M._histogram_roi = roi
        try:
            M._compose_processed_bgr(grey())
        except Exception as e:
            ok = False
            print(f"    raised on roi={roi}: {e}")
    check("a ROI on or past the frame boundary does not raise", ok)
    M._histogram_roi = None

    # --- PHASE 2: the recording must draw what the CANVAS draws ------------
    # These failed before Phase 2 and are the reason this section exists. The
    # recording drew a cyan solid ROI where the canvas draws yellow and dashed,
    # and drew no quad, no contours and no text at all.
    import re
    JS = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    body = JS[JS.index("function redrawCanvas()"):]
    body = body[:body.index("\n  function ")] if "\n  function " in body else body

    # Every colour the recording uses must be the canvas's, in BGR. The canvas
    # writes some colours short (#ff0), which CSS expands to #ffff00.
    def bgr_of(hexrgb):
        h = hexrgb[1:]
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
        return (b, g, r)

    check("the ROI colour is the canvas's yellow #ff0",
          M._OV_ROI == bgr_of("#ff0") and 'ctx.strokeStyle = "#ff0"' in body,
          f"{M._OV_ROI} vs canvas #ff0")
    check("idle gates are the canvas's #f33 and lit are #0f0",
          M._OV_IDLE == bgr_of("#f33") and M._OV_LIT == bgr_of("#0f0"))
    check("the quad colours match the canvas",
          M._OV_QUAD == bgr_of("#78c8ff") and M._OV_QUAD_LIT == bgr_of("#3cdc5a"),
          f"{M._OV_QUAD} / {M._OV_QUAD_LIT}")
    check("the contour colours match the canvas",
          M._OV_CONTOUR == bgr_of("#46eb78")
          and M._OV_CONTOUR_FILL == bgr_of("#ffd65c"))

    # The geometry the canvas hardcodes must be mirrored here. M1: the drawing
    # lives in app/overlay.py (the compose worker imports it), so the source
    # assertions point there.
    import app.overlay as OV
    check("the ROI is DASHED, as the canvas draws it",
          M._OV_ROI_DASH == 6 and "setLineDash([6, 4])" in body)
    check("the quad is drawn, which it was not before Phase 2",
          "_OV_QUAD" in inspect.getsource(OV._ov_array)
          and "quad" in inspect.getsource(OV._ov_array))
    check("droplet contours are drawn, which they were not before Phase 2",
          "contours" in inspect.getsource(OV._ov_array))
    check("the gate tag is drawn below the line, as the canvas does",
          "_ov_text_centred" in inspect.getsource(OV._ov_array)
          and "_OV_TAG_DY" in inspect.getsource(OV._ov_array))
    check("the tracker name is drawn above the line, as the canvas does",
          "_OV_NAME_DY" in inspect.getsource(OV._ov_array))
    check("the endpoint circles the canvas does not draw are gone",
          "cv2.circle(img, p," not in inspect.getsource(OV._draw_gate),
          "the recording had gate endpoint dots the operator never saw live")

    # The strongest statement of parity: every literal colour the canvas draws
    # in redrawCanvas must have a BGR twin here, and vice versa.
    js_cols = set(re.findall(r'#[0-9a-fA-F]{6}', body))
    ours = {M._OV_IDLE, M._OV_LIT, M._OV_ROI, M._OV_QUAD, M._OV_QUAD_LIT,
            M._OV_CONTOUR, M._OV_CONTOUR_FILL}
    missing = {c for c in js_cols if bgr_of(c) not in ours}
    check("every colour the canvas draws has a BGR twin here", not missing,
          f"canvas has {sorted(missing)} with no counterpart")

    M._tracker_engine.clear_all()

    print(f"\n{'FAILED: ' + ', '.join(_fails) if _fails else 'colour view composition is correct'}")
    return 1 if _fails else 0


def check_gate_colours(img, t):
    """Sample a pixel midway along each gate line and report its colour."""
    def at(g):
        mx = int((g.point_a[0] + g.point_b[0]) / 2)
        my = int((g.point_a[1] + g.point_b[1]) / 2)
        return tuple(int(v) for v in img[my, mx])
    start = at(t.start_gate)
    end = at(t.end_gate)
    print(f"    start gate pixel {start}, end gate pixel {end}")
    return start == M._OV_LIT and end == M._OV_IDLE


if __name__ == "__main__":
    sys.exit(main())
