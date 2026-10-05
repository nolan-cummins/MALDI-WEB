"""Overlay drawing, as pure data in -> pixels out.

M1: this module is the single source of truth for what processed.mkv draws.
It is imported by BOTH the server (inline fallback path in app.main) and the
compose worker PROCESS (app/composeproc.py), which is why it must never import
anything from the app (no camera, no pypylon, no state): a Windows spawn worker
re-imports this module in a fresh interpreter.

Everything draws from a SPEC -- a plain dict of numbers/lists, JSON-able, built
per frame by app.main's `_overlay_spec()` from the live tracker objects. The
worker cannot see those objects; the server serializes them into the spec and
posts it alongside the frame. Drawing from the same spec in both places is what
makes the worker's output byte-identical to the inline path (checked byte-for-
byte by tools/compose_worker_check.py).

The code is a direct transcription of the canvas's draw order (app.js
redrawCanvas), pinned by tools/phase7i_overlay_check.py.
"""
import time

import cv2
import numpy as np

_OV_IDLE = (51, 51, 255)        # BGR, = the canvas's #f33
_OV_LIT = (0, 255, 0)           # BGR, = the canvas's #0f0
_OV_ROI = (0, 255, 255)         # BGR for #ff0 -- PHASE 2: the canvas draws the
                                # ROI yellow and dashed, not cyan and solid
_OV_QUAD = (255, 200, 120)      # BGR for #78c8ff: the array channel outline
_OV_QUAD_LIT = (90, 220, 60)    # BGR for #3cdc5a: same, while flashing
_OV_CONTOUR = (120, 235, 70)    # BGR for #46eb78: a droplet outline
_OV_CONTOUR_FILL = (92, 214, 255)  # BGR for #ffd65c: the droplet fill

_OV_DISABLED = (128, 128, 128)  # BGR, grey: a tracker the operator switched off

# All sizes below are CSS pixels, exactly as redrawCanvas writes them; _scale()
# turns them into frame pixels.
_OV_ROI_DASH = 6                 # ctx.setLineDash([6, 4]) for the ROI
_OV_QUAD_DASH = 7                # ctx.setLineDash([7, 4]) for the quad
_OV_NAME_DY = 8                  # the tracker name sits this far above its gate
_OV_TAG_DY = 15                  # the gate tag sits this far below it
_OV_NAME_DX = 4                  # and the name this far right of the endpoint
_OV_FONT_PX = 12.0               # "12px monospace" on the canvas
_OV_TAG_FONT_PX = 11.0           # "11px monospace" on the canvas

_OV_MAX_CONTOURS = 10
# Per-contour point cap, same reasoning: bounding the worst case for ANY input.
_OV_MAX_CONTOUR_PTS = 64

_OV_FLASH_MS = 50.0       # the canvas's TRACKER_FLASH_MS, so the recording and
_FLASH_S = _OV_FLASH_MS / 1000.0   # the screen agree on how long a gate stays lit


def gate_is_lit(flash_at, flash_gate, tag):
    """True if this gate flashed recently. Mirrors gateIsFlashing() in
    static/app.js: the flash is a short PULSE driven by the most recent real
    detection, not a level, so it expires after _FLASH_S.

    PHASE 1 fixed two bugs that together made this ALWAYS return False, so no
    array gate could ever render green in a recording:

    1. The clock. `trackers.py` stamps `_last_edge_at` with `time.time()`
       (epoch seconds, ~1.79e9). This used to compare it against
       `time.monotonic()` (seconds since boot, small), so the difference was
       hugely NEGATIVE and the `> _FLASH_S` expiry test never fired. The pulse
       could not expire. Using time.time() on both sides fixes it.
    2. The tag. The array sets `_last_edge_gate` to lowercase "start"/"end"
       (trackers.py `_action_edge`), while this function was handed the gate's
       DISPLAY name, "Start"/"End". Those never compare equal, so the flash was
       discarded even when it was fresh.

    A pulse with no gate name lights every gate of that tracker, exactly as the
    canvas does.
    """
    if not flash_at:
        return False
    if (time.time() - flash_at) > _FLASH_S:
        return False
    if not flash_gate or tag is None:
        return True
    # Case-insensitive on purpose: the producers disagree about capitalisation
    # ("start" from _action_edge, "Start" from LineGate.name), and normalising
    # here is cheaper than a rename rippling through the trackers and the CSV.
    return flash_gate.strip().lower() == str(tag).strip().lower()



# ── Scale: the canvas draws in CSS pixels ────────────────────────────────────
# Every size in redrawCanvas (12px text, lineWidth 2, setLineDash([6, 4]), the
# 8 px name offset...) is in CSS pixels of the VIEW, drawn over a frame that is
# scaled to fit it. The recording has no view, so it needs "frame pixels per
# CSS pixel". The browser reports it at record start (spec["scale"], from the
# operator's actual view); without that, a 1560 px wide view is assumed.
#
# This used to scale by frame HEIGHT against 442 px (the old cropped ROI), so a
# full 1936x1216 frame drew 2.75x everything: 33 px Hershey text, 6 px lines,
# and dashes so short they read as solid.
_REF_VIEW_W = 1560.0


def _scale(spec, w):
    s = spec.get("scale")
    try:
        sx, sy = float(s[0]), float(s[1])
        if 0.1 <= sx <= 20 and 0.1 <= sy <= 20:
            return sx, sy
    except (TypeError, ValueError, IndexError):
        pass
    k = max(1.0, w / _REF_VIEW_W)
    return k, k


def _thick(lw, s):
    """A canvas lineWidth in CSS px -> an integer cv2 thickness."""
    return max(1, int(round(lw * s)))


# ── Text: the canvas's own font ──────────────────────────────────────────────
# tools/build_overlay_font.py renders "monospace" in Chromium into a glyph
# atlas; labels are assembled from it at the atlas size and scaled down, so the
# recording shows the same face as the screen instead of a Hershey stroke font.
_FONT = {"loaded": False}
_LABELS: dict = {}


def _font():
    if not _FONT["loaded"]:
        _FONT["loaded"] = True
        import json
        from pathlib import Path
        base = Path(__file__).resolve().parent / "assets"
        try:
            meta = json.loads((base / "overlay_font.json").read_text(encoding="utf-8"))
            atlas = cv2.imread(str(base / "overlay_font.png"), cv2.IMREAD_GRAYSCALE)
            if atlas is not None:
                meta["atlas"] = atlas
                meta["index"] = {c: i for i, c in enumerate(meta["chars"])}
                _FONT["meta"] = meta
        except Exception:
            pass
    return _FONT.get("meta")


def _label(text, px):
    """(alpha mask 0..1, ascent, advance width) for `text` at `px` frame
    pixels, or None when the atlas is unavailable. Cached: the same few labels
    are drawn on every frame."""
    key = (text, round(px, 2))
    hit = _LABELS.get(key)
    if hit is not None:
        return hit
    f = _font()
    if f is None:
        return None
    cw, ch = f["cell_w"], f["cell_h"]
    idx = [f["index"].get(c, f["index"]["?"]) for c in text]
    total = sum(f["advance"][i] for i in idx)
    big = np.zeros((ch, int(np.ceil(total)) + cw), np.uint8)
    x = 0.0
    for i in idx:
        xi = int(round(x))
        np.maximum(big[:, xi:xi + cw], f["atlas"][:, i * cw:(i + 1) * cw],
                   out=big[:, xi:xi + cw])
        x += f["advance"][i]
    k = px / float(f["px"])
    out_w = max(1, int(round(big.shape[1] * k)))
    out_h = max(1, int(round(ch * k)))
    small = cv2.resize(big, (out_w, out_h), interpolation=cv2.INTER_AREA)
    hit = (small.astype(np.float32) / 255.0, f["ascent"] * k, total * k)
    if len(_LABELS) > 256:
        _LABELS.clear()
    _LABELS[key] = hit
    return hit


def _ov_text(img, text, x, y, colour, px, align="left"):
    """ctx.fillText(text, x, y) with textBaseline "alphabetic": `y` is the
    baseline, `x` the left edge or (align="center") the middle."""
    text = str(text)
    lab = _label(text, px)
    if lab is None:
        # No atlas: fall back to Hershey at the same size rather than no label.
        scale = px / 22.0
        (tw, _), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, 1)
        x0 = x - tw / 2.0 if align == "center" else x
        cv2.putText(img, text.replace("●", "*"), (int(round(x0)), int(round(y))),
                    cv2.FONT_HERSHEY_SIMPLEX, scale, colour, 1, cv2.LINE_AA)
        return
    mask, ascent, width = lab
    x0 = int(round(x - width / 2.0 if align == "center" else x))
    y0 = int(round(y - ascent))
    h, w = img.shape[:2]
    mh, mw = mask.shape
    ax0, ay0 = max(0, x0), max(0, y0)
    ax1, ay1 = min(w, x0 + mw), min(h, y0 + mh)
    if ax1 <= ax0 or ay1 <= ay0:
        return
    m = mask[ay0 - y0:ay1 - y0, ax0 - x0:ax1 - x0, None]
    roi = img[ay0:ay1, ax0:ax1].astype(np.float32)
    roi += (np.array(colour, np.float32) - roi) * m
    img[ay0:ay1, ax0:ax1] = np.clip(roi + 0.5, 0, 255).astype(np.uint8)


# ── Strokes ──────────────────────────────────────────────────────────────────
_DASH_CACHE = {}


def _dashes(points, closed, on, off):
    """ctx.setLineDash([on, off]) along a path, as 2-point segments.

    The dash phase runs on around corners, as the canvas's does, rather than
    restarting at each edge. Cached by geometry: the ROI and the channel quad
    are the same from frame to frame.
    """
    key = (tuple((round(p[0], 1), round(p[1], 1)) for p in points), closed,
           round(on, 2), round(off, 2))
    segs = _DASH_CACHE.get(key)
    if segs is not None:
        return segs
    pts = [np.array(p, np.float64) for p in points]
    if closed:
        pts.append(pts[0])
    period = on + off
    phase = 0.0
    out = []
    for a, b in zip(pts[:-1], pts[1:]):
        d = b - a
        length = float(np.hypot(d[0], d[1]))
        if length < 1e-6:
            continue
        u = d / length
        starts = np.arange(-phase, length, period)
        s0 = np.maximum(starts, 0.0)
        s1 = np.minimum(starts + on, length)
        keep = s1 > s0
        s0, s1 = s0[keep], s1[keep]
        seg = np.empty((s0.size, 2, 2), np.float64)
        seg[:, 0] = a + u * s0[:, None]
        seg[:, 1] = a + u * s1[:, None]
        out.append(np.round(seg).astype(np.int32))
        phase = (phase + length) % period
    segs = [s.reshape(2, 1, 2) for arr in out for s in arr]
    if len(_DASH_CACHE) > 16:
        _DASH_CACHE.clear()
    _DASH_CACHE[key] = segs
    return segs


def _stroke(img, points, colour, lw, s, closed=False, dash=None, alpha=1.0,
            aa=True):
    """ctx.stroke() of a polyline: `lw` and `dash` in CSS px, scaled by `s`.

    A translucent stroke (the quad is rgba(...,.75)) is drawn into a mask over
    its own bounding box and composited, since cv2 has no alpha on BGR.
    """
    if len(points) < 2:
        return
    th = _thick(lw, s)
    if dash:
        polys = _dashes(points, closed, dash[0] * s, dash[1] * s)
        is_closed = False
    else:
        polys = [np.array([[int(round(p[0])), int(round(p[1]))] for p in points],
                          np.int32).reshape(-1, 1, 2)]
        is_closed = closed
    if not polys:
        return
    line = cv2.LINE_AA if aa else cv2.LINE_8
    if alpha >= 0.999:
        cv2.polylines(img, polys, is_closed, colour, th, line)
        return
    h, w = img.shape[:2]
    allp = np.concatenate([p.reshape(-1, 2) for p in polys])
    x0 = max(0, int(allp[:, 0].min()) - th - 1)
    y0 = max(0, int(allp[:, 1].min()) - th - 1)
    x1 = min(w, int(allp[:, 0].max()) + th + 2)
    y1 = min(h, int(allp[:, 1].max()) + th + 2)
    if x1 <= x0 or y1 <= y0:
        return
    mask = np.zeros((y1 - y0, x1 - x0), np.uint8)
    shift = np.array([x0, y0], np.int32)
    cv2.polylines(mask, [p - shift for p in polys], is_closed, 255, th, line)
    m = (mask.astype(np.float32) * (alpha / 255.0))[:, :, None]
    roi = img[y0:y1, x0:x1].astype(np.float32)
    roi += (np.array(colour, np.float32) - roi) * m
    img[y0:y1, x0:x1] = np.clip(roi + 0.5, 0, 255).astype(np.uint8)

def _fill(img, poly, colour, alpha):
    """ctx.fill() of one polygon at `alpha`, composited over the polygon's own
    bounding box only. A full-frame mask cost a 2.3 MB memset and nonzero scan
    per droplet at 1936x1216 (~7 ms each); the box is a few hundred pixels."""
    h, w = img.shape[:2]
    x0 = max(0, int(poly[:, :, 0].min()))
    y0 = max(0, int(poly[:, :, 1].min()))
    x1 = min(w, int(poly[:, :, 0].max()) + 1)
    y1 = min(h, int(poly[:, :, 1].max()) + 1)
    if x1 <= x0 or y1 <= y0:
        return
    mask = np.zeros((y1 - y0, x1 - x0), np.uint8)
    cv2.fillPoly(mask, [poly - np.array([x0, y0], np.int32)], 255)
    m = (mask.astype(np.float32) * (alpha / 255.0))[:, :, None]
    roi = img[y0:y1, x0:x1].astype(np.float32)
    roi += (np.array(colour, np.float32) - roi) * m
    img[y0:y1, x0:x1] = np.clip(roi + 0.5, 0, 255).astype(np.uint8)


class _Ctx:
    """The two pieces of canvas state redrawCanvas lets leak between draws.

    It sets lineWidth = 2 and "12px monospace" once, and later draws change
    them without restoring: after an array's quad the width is 1.5, after a
    droplet contour 1; after an array's tags the font is 11px. So the ROI
    rectangle, drawn last, is 1 px on screen whenever a droplet is in view, and
    a second tracker's gates are thinner than the first's. Mirroring that state
    is what makes the recording look like the screen, not like the intent.
    """
    __slots__ = ("lw", "font")

    def __init__(self):
        self.lw = 2.0
        self.font = _OV_FONT_PX


def _ov_array(img, t, s, colour, ctx):
    """The canvas's array branch (app.js redrawCanvas) transcribed to cv2.

    `t` is a spec dict: {"name", "start_gate", "end_gate", "quad", "contours",
    "flash_at", "flash_gate"}; `s` = (sx, sy) frame px per CSS px.
    """
    sx, sy = s
    sm = (sx + sy) / 2.0
    flash_at, flash_gate = t.get("flash_at", 0.0), t.get("flash_gate")
    lit_any = gate_is_lit(flash_at, flash_gate, None)
    for i, (g, tag) in enumerate(((t.get("start_gate"), "start"),
                                  (t.get("end_gate"), "end"))):
        if g is None or not g.get("a") or not g.get("b"):
            continue
        # The label is the canvas's literal "start"/"end"; the flash is matched
        # against the gate's own name, which is what `_last_edge_gate` carries.
        lit = gate_is_lit(flash_at, flash_gate, g.get("name") or tag)
        c = colour or (_OV_LIT if lit else _OV_IDLE)
        a, b = g["a"], g["b"]
        _stroke(img, [a, b], c, ctx.lw, sm)
        ctx.font = _OV_TAG_FONT_PX
        _ov_text(img, tag, (a[0] + b[0]) / 2.0, b[1] + _OV_TAG_DY * sy, c,
                 ctx.font * sy, align="center")
        if i == 0:
            ctx.font = _OV_FONT_PX
            _ov_text(img, t["name"] + (" ●" if lit and colour is None else ""),
                     a[0] + _OV_NAME_DX * sx, a[1] - _OV_NAME_DY * sy, c,
                     ctx.font * sy)

    quad = t.get("quad")
    contours = t.get("contours") or []
    if quad and len(quad) == 4:
        ctx.lw = 1.5
        if colour is not None:
            qc, qa = colour, 1.0
        elif lit_any:
            qc, qa = _OV_QUAD_LIT, 0.9        # rgba(60,220,90,.9)
        else:
            qc, qa = _OV_QUAD, 0.75           # rgba(120,200,255,.75)
        _stroke(img, quad, qc, ctx.lw, sm, closed=True,
                dash=(_OV_QUAD_DASH, 4), alpha=qa)
    for c_ in contours[:_OV_MAX_CONTOURS]:
        pts = c_.get("points") if isinstance(c_, dict) else c_
        if not pts or len(pts) < 3:
            continue
        partial = bool(c_.get("partial")) if isinstance(c_, dict) else False
        if len(pts) > _OV_MAX_CONTOUR_PTS:
            step = len(pts) / _OV_MAX_CONTOUR_PTS
            pts = [pts[int(i * step)] for i in range(_OV_MAX_CONTOUR_PTS)]
        ctx.lw = 2.0
        # Stroke, then fill over it, in the canvas's order. A plug running off
        # an end of the array (partial mode) is dashed, as on screen.
        _stroke(img, pts, _OV_CONTOUR, ctx.lw, sm, closed=True,
                dash=(6, 4) if partial else None, alpha=0.95)
        _fill(img, np.array(pts, dtype=np.float64).round().astype(np.int32)
              .reshape(-1, 1, 2), _OV_CONTOUR_FILL, 0.16)
        ctx.lw = 1.0


def compose_bgr(gray, spec, dst=None):
    """Grey image -> BGR canvas with the ROI and the trackers drawn on it.

    THE one compose for processed.mkv: called with the same spec by the server
    (inline fallback) and the compose worker process, which is what makes the
    two outputs byte-identical.

    `dst` (worker path only): a preallocated (h, w, 3) uint8 array the result
    is composed INTO, saving a full-frame copy per frame. The inline path
    passes None and allocates as before -- same pixels either way.
    """
    if gray.dtype == np.uint16:
        base = (gray >> 4).astype(np.uint8)
    else:
        base = gray
    if base.ndim == 3:
        img = base.copy()
    else:
        img = cv2.cvtColor(base, cv2.COLOR_GRAY2BGR, dst=dst) \
            if dst is not None else cv2.cvtColor(base, cv2.COLOR_GRAY2BGR)
    if dst is not None and img is not dst:
        # 3-channel source or another surprise: fall back to copying.
        np.copyto(dst, img)
    img = dst if dst is not None else img
    h, w = img.shape[:2]
    s = _scale(spec, w)
    sm = (s[0] + s[1]) / 2.0
    ctx = _Ctx()

    # Same order as redrawCanvas: every tracker, then the ROI on top.
    for t in spec.get("trackers") or []:
        colour = None if t.get("enabled", True) else _OV_DISABLED
        if t.get("type") == "array":
            _ov_array(img, t, s, colour, ctx)
            continue
        # A line tracker: the canvas draws its FIRST gate only, with the name
        # above it in whatever font the previous tracker left set.
        gates = t.get("gates") or []
        g = gates[0] if gates else None
        if not g or not g.get("a") or not g.get("b"):
            continue
        lit = gate_is_lit(t.get("flash_at", 0.0), t.get("flash_gate"), None)
        c = colour or (_OV_LIT if lit else _OV_IDLE)
        a = g["a"]
        _stroke(img, [a, g["b"]], c, ctx.lw, sm)
        _ov_text(img, t["name"] + (" ●" if lit and colour is None else ""),
                 a[0] + _OV_NAME_DX * s[0], a[1] - 6 * s[1], c, ctx.font * s[1])

    roi = spec.get("roi")
    if roi:
        x1, y1, x2, y2 = (int(round(v)) for v in roi)
        x1, x2 = sorted((max(0, min(w - 1, x1)), max(0, min(w - 1, x2))))
        y1, y2 = sorted((max(0, min(h - 1, y1)), max(0, min(h - 1, y2))))
        if x2 > x1 and y2 > y1:
            # Not anti-aliased: it is axis-aligned, so AA buys nothing visible.
            _stroke(img, [(x1, y1), (x2, y1), (x2, y2), (x1, y2)], _OV_ROI,
                    ctx.lw, sm, closed=True, dash=(_OV_ROI_DASH, 4), aa=False)
    return img
