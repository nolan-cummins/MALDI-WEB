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

_OV_LINE_W = 2                   # ctx.lineWidth = 2
_OV_QUAD_W = 2                   # the canvas uses 1.5; 2 is the nearest integer
_OV_ROI_DASH = 6                 # ctx.setLineDash([6, 4]) for the ROI
_OV_QUAD_DASH = 7                # ctx.setLineDash([7, 4]) for the quad
_OV_NAME_DY = 8                  # the tracker name sits this far above its gate
_OV_TAG_DY = 15                  # the gate tag sits this far below it
_OV_NAME_DX = 4                  # and the name this far right of the endpoint
_OV_REF_H = 442.0                # frame height the font sizes were tuned at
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

def _ov_text(img, text, org, colour, px, h):
    """One label, positioned the way the canvas positions it.

    app.js uses ctx.fillText with textAlign left or center. cv2.putText only
    centres (and has a Hershey font, not a browser's), so alignment is emulated
    by shifting the origin. The dot the canvas appends to a flashing tracker's
    name has no Hershey equivalent, so it is drawn as a filled circle, which is
    what it reads as on screen anyway.
    """
    scale = _ov_font(px, h) / 12.0
    thickness = max(1, int(round(scale)))
    (tw, th), _ = cv2.getTextSize(str(text), cv2.FONT_HERSHEY_SIMPLEX,
                                  scale, thickness)
    x, y = int(round(org[0])), int(round(org[1]))
    cv2.putText(img, str(text), (x, y), cv2.FONT_HERSHEY_SIMPLEX,
                scale, colour, thickness, cv2.LINE_AA)
    return tw, th


def _ov_text_centred(img, text, centre_x, y, colour, px, h):
    scale = _ov_font(px, h) / 12.0
    thickness = max(1, int(round(scale)))
    (tw, _), _ = cv2.getTextSize(str(text), cv2.FONT_HERSHEY_SIMPLEX,
                                 scale, thickness)
    _ov_text(img, text, (centre_x - tw / 2.0, y), colour, px, h)


def _ov_dashed_rect(img, x1, y1, x2, y2, colour, on, off, weight):
    """A dashed rectangle, matching ctx.setLineDash + strokeRect.

    Every dash used to be its own cv2.line call -- 600+ calls per frame for a
    full-height ROI, each a separate GIL acquisition while the capture thread
    is trying to make its 1.77 ms turn. Live, that showed up as fps_measured
    dropping to ~356 the moment recording started.

    The dash positions are generated vectorized, and the generated geometry is
    CACHED: the ROI does not move between frames (it is a user-set rectangle),
    so regenerating ~600 segments every frame is pure waste. Cache key is the
    full rectangle + dash pattern; an ROI edit simply misses and regenerates.
    """
    x1, x2 = min(x1, x2), max(x1, x2)
    y1, y2 = min(y1, y2), max(y1, y2)
    period = on + off
    key = (x1, y1, x2, y2, on, off)
    lines = _DASH_CACHE.get(key)
    if lines is None:
        lines = []

        def edge(ax, ay, bx, by):
            length = ((bx - ax) ** 2 + (by - ay) ** 2) ** 0.5
            if length < 1e-6:
                return
            ux, uy = (bx - ax) / length, (by - ay) / length
            n = int(np.ceil(length / period))
            pos = np.arange(n, dtype=np.float64) * period
            end = np.minimum(pos + on, length)
            keep = pos < length
            pos, end = pos[keep], end[keep]
            segs = np.empty((pos.size, 2, 2), dtype=np.int32)
            segs[:, 0, 0] = np.round(ax + ux * pos)
            segs[:, 0, 1] = np.round(ay + uy * pos)
            segs[:, 1, 0] = np.round(ax + ux * end)
            segs[:, 1, 1] = np.round(ay + uy * end)
            lines.append(segs.reshape(-1, 1, 2))

        edge(x1, y1, x2, y1)
        edge(x2, y1, x2, y2)
        edge(x2, y2, x1, y2)
        edge(x1, y2, x1, y1)
        if not lines:
            return
        if len(_DASH_CACHE) > 8:
            _DASH_CACHE.clear()
        _DASH_CACHE[key] = lines
    # polylines wants (N,1,2) int32; each open polyline is drawn as its own
    # entry, so the dashes stay separate strokes exactly as cv2.line drew them.
    # NO anti-aliasing on purpose: LINE_AA on ~300 separate 2px strokes costs
    # 1.12 ms/frame vs 0.17 ms plain -- 6.5x for a sub-pixel softening the
    # operator cannot see on a dashed guide. Everything else stays LINE_AA.
    cv2.polylines(img, lines, False, colour, weight)


_DASH_CACHE = {}


def _ov_font(px, h):
    """Scale a canvas font size to this frame's height."""
    return max(0.35, px * (h / _OV_REF_H))


def _draw_gate(img, g, colour):
    """One gate as a line through its two points.

    PHASE 2: the endpoint circles this used to draw are GONE. The canvas draws
    a bare line, so the recording had a mark on it the operator never saw live.
    `g` is a spec gate dict: {"name", "a", "b"} with plain [x, y] lists.
    """
    if g is None:
        return
    a, b = g.get("a"), g.get("b")
    if not a or not b:
        return
    p1 = (int(round(a[0])), int(round(a[1])))
    p2 = (int(round(b[0])), int(round(b[1])))
    cv2.line(img, p1, p2, colour, _OV_LINE_W, cv2.LINE_AA)


def _ov_blend_masked(img, mask, colour, alpha, bbox=None):
    """Composite a flat colour through a mask, proportional to the FILLED
    pixels, not to the bounding box.

    History: the naive version cost three passes over every pixel (8.4 ms
    against a 2.30 ms budget at 434 fps). Cropping to the mask's bounding box
    fixed that for tight clusters -- but a NOISY channel scatters contours
    across the whole frame, the bbox becomes the whole frame, and the blend
    was back to 2.5 ms/frame on the real scene (worker compose measured
    4.35 ms with spread contours vs 1.41 ms clustered). So: find the filled
    pixels with one nonzero pass, gather them flat, blend the flat array,
    scatter back. Cost is now proportional to what is actually drawn, whatever
    its shape (~0.5 ms worst case).

    `bbox` is accepted for compatibility and ignored: the gather/scatter path
    beats bbox-cropping at both extremes.

    The blended pixels are exactly those where mask != 0, computed the same
    way as the old np.where path (addWeighted with the same alpha), so the
    output bytes are identical to every previous version.
    """
    ys, xs = np.nonzero(mask)
    if xs.size == 0:
        return
    flat = img.reshape(-1, 3)
    idx = ys * img.shape[1] + xs
    px = flat[idx]
    flat[idx] = cv2.addWeighted(
        px, 1.0 - alpha, np.full_like(px, colour), alpha, 0.0)

def _ov_array(img, t, h, w, colour):
    """The array tracker: quad, contours, two gates, and both sets of labels.

    This is the canvas's array branch (app.js `if (t.type === "array")` inside
    the trackersCache.forEach) transcribed to cv2. `t` is a spec dict:
    {"name", "start_gate", "end_gate", "quad", "contours", "flash_at",
    "flash_gate"} with plain numbers/lists.
    """
    flash_at, flash_gate = t.get("flash_at", 0.0), t.get("flash_gate")
    lit_any = gate_is_lit(flash_at, flash_gate, None)
    gates = [(t.get("start_gate"), "start"), (t.get("end_gate"), "end")]
    for i, (g, fallback_tag) in enumerate(gates):
        if g is None or not g.get("a") or not g.get("b"):
            continue
        # The canvas's tag is the literal "start"/"end"; the gate's own name is
        # what `_last_edge_gate` carries, and it defaults to "Start"/"End".
        # `gate_is_lit` compares case-insensitively for exactly this reason.
        tag = g.get("name") or fallback_tag
        lit = gate_is_lit(flash_at, flash_gate, tag)
        c = colour or (_OV_LIT if lit else _OV_IDLE)
        _draw_gate(img, g, c)
        a = g["a"]
        b = g["b"]
        # Tag below the line, centred on the gate's midpoint (ctx.textAlign
        # = "center" on the canvas).
        _ov_text_centred(img, tag, (a[0] + b[0]) / 2.0, b[1] + _OV_TAG_DY,
                         c, _OV_TAG_FONT_PX, h)
        if i == 0:
            # The name goes above the FIRST gate only, and turns green with it.
            nc = colour or (_OV_LIT if lit else _OV_IDLE)
            _ov_text(img, t["name"], (a[0] + _OV_NAME_DX, a[1] - _OV_NAME_DY),
                     nc, _OV_FONT_PX, h)
            if lit and colour is None:
                # The " ●" the canvas appends. cv2's Hershey font has no bullet,
                # so it is a filled dot, which is what it reads as.
                fscale = _ov_font(_OV_FONT_PX, h) / 12.0
                fth = max(1, int(round(fscale)))
                (tw, th), _ = cv2.getTextSize(t["name"], cv2.FONT_HERSHEY_SIMPLEX,
                                              fscale, fth)
                r = max(1, int(round(th * 0.18)))
                cv2.circle(img, (int(a[0] + _OV_NAME_DX) + tw + 2 * r,
                                 int(a[1] - _OV_NAME_DY) - int(th * 0.3)),
                           r, _OV_LIT, -1, cv2.LINE_AA)

    # Channel outline + per-droplet contours, in frame pixels, from the same
    # perspective transform the profile is read through.
    quad = t.get("quad")
    if quad and len(quad) >= 3:
        pts = np.array([[int(round(p[0])), int(round(p[1]))] for p in quad],
                       dtype=np.int32).reshape(-1, 1, 2)
        qc = colour or (_OV_QUAD_LIT if lit_any else _OV_QUAD)
        cv2.polylines(img, [pts], True, qc, _OV_QUAD_W, cv2.LINE_AA)
    polys = []
    # M1.5: the blend bbox is derived from the contour points themselves, so
    # _ov_blend_masked needs no full-frame np.nonzero scan.
    xs_min = ys_min = None
    xs_max = ys_max = -1
    # Bounded on purpose. Each contour costs a Python-level point conversion
    # before any cv2 call, and an empty or noisy channel produces HUNDREDS of
    # them -- Recording/proc_spool was measured at 38.9 ms/frame with the noise
    # this instrument actually sees, against a 2.30 ms budget at 434 fps. The
    # browser canvas draws them for free because canvas2d is on the GPU; here
    # every contour is Python work.
    #
    # The cap bounds the worst case for ANY input, which a per-contour
    # optimisation does not: a channel that finds 5000 spurious droplets would
    # still cost 5000 conversions. Which contours are kept is the tracker's
    # order, largest-first as it emits them, and the count is reported so a
    # truncated overlay is visible rather than silently partial.
    src = (t.get("contours") or [])[:_OV_MAX_CONTOURS]
    for c_ in src:
        pts = c_ if not isinstance(c_, dict) else c_.get("points")
        if not pts or len(pts) < 3:
            continue
        # Point-count guard: production contours are 4-point quads, but the cap
        # must bound ANY producer -- a future contour source emitting hundreds
        # of points would otherwise convert them Python-side per frame. List
        # slicing is stride-cheap; the numeric conversion happens once, capped.
        if len(pts) > _OV_MAX_CONTOUR_PTS:
            step = len(pts) / _OV_MAX_CONTOUR_PTS
            pts = [pts[int(i * step)] for i in range(_OV_MAX_CONTOUR_PTS)]
        arr = np.array(pts, dtype=np.int32).reshape(-1, 1, 2)
        polys.append(arr)
        x0_, x1_ = int(arr[:, :, 0].min()), int(arr[:, :, 0].max()) + 1
        y0_, y1_ = int(arr[:, :, 1].min()), int(arr[:, :, 1].max()) + 1
        xs_min = x0_ if xs_min is None else min(xs_min, x0_)
        ys_min = y0_ if ys_min is None else min(ys_min, y0_)
        xs_max = max(xs_max, x1_)
        ys_max = max(ys_max, y1_)
    if polys:
        # The canvas fills each droplet with rgba(255,214,92,.16) under a #46eb78
        # outline, and cv2 has no alpha on a BGR image, so the fill is composited.
        #
        # The mask is FULL FRAME on purpose. An earlier version cropped to the
        # contours' bounding box first, which required shifting every polygon
        # into mask coordinates -- a Python-level numpy subtraction per contour.
        # With a dozen contours that is free; with the several hundred a noisy
        # channel produces it dominated the frame, and Recording/proc_spool
        # measured 8.2 ms against a 2.30 ms budget. A uint8 mask is one memset,
        # and cv2.fillPoly clips it to the frame, so the single C call does all
        # the work with no per-contour Python at all. The expensive part -- the
        # blend -- is still restricted to the mask's bounding box.
        h_, w_ = img.shape[:2]
        bbox = (max(0, xs_min), max(0, ys_min),
                min(w_, xs_max), min(h_, ys_max))
        mask = _mask_buf(h_, w_)
        cv2.fillPoly(mask, polys, 255)
        _ov_blend_masked(img, mask, _OV_CONTOUR_FILL, 0.16, bbox=bbox)
        cv2.polylines(img, polys, True, _OV_CONTOUR, _OV_LINE_W, cv2.LINE_AA)

# --PART5--

_mask_buf_cache = {"key": None, "buf": None}


def _mask_buf(h, w):
    """A reusable uint8 mask buffer. One allocation per (h, w) instead of one
    per frame; the caller's fillPoly overwrites every byte it needs, so no
    memset-zero is required (fillPoly sets pixels to 255, and the blend reads
    only the bbox, which fillPoly has written)."""
    key = (h, w)
    if _mask_buf_cache["key"] != key:
        _mask_buf_cache["key"] = key
        _mask_buf_cache["buf"] = np.zeros((h, w), np.uint8)
    else:
        buf = _mask_buf_cache["buf"]
        buf[...] = 0
    return _mask_buf_cache["buf"]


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

    # PHASE 2: everything below now draws WHAT THE CANVAS DRAWS, in the same
    # order. The previous version of this function drew a cyan solid rectangle
    # for the ROI (the canvas draws yellow and dashed) and nothing else that was
    # not a bare gate line -- no channel quad, no droplet contours, no labels --
    # plus endpoint circles the canvas does not have. An operator comparing the
    # recording to the screen saw two different pictures.

    roi = spec.get("roi")
    if roi:
        x1, y1, x2, y2 = (int(round(v)) for v in roi)
        x1, x2 = sorted((max(0, min(w - 1, x1)), max(0, min(w - 1, x2))))
        y1, y2 = sorted((max(0, min(h - 1, y1)), max(0, min(h - 1, y2))))
        if x2 > x1 and y2 > y1:
            _ov_dashed_rect(img, x1, y1, x2, y2, _OV_ROI,
                            _OV_ROI_DASH, 4, _OV_LINE_W)

    for t in spec.get("trackers") or []:
        enabled = t.get("enabled", True)
        colour = None if enabled else _OV_DISABLED
        if t.get("type") == "array":
            _ov_array(img, t, h, w, colour)
        else:
            for i, g in enumerate(t.get("gates") or []):
                tag = (g.get("name") if g.get("name") else str(i))
                lit = gate_is_lit(t.get("flash_at", 0.0),
                                  t.get("flash_gate"), tag)
                c = colour or (_OV_LIT if lit else _OV_IDLE)
                _draw_gate(img, g, c)
                a = g.get("a")
                if a:
                    # The canvas puts the name above the line and appends a dot
                    # while it flashes, in the same colour as the line.
                    _ov_text(img, t["name"] + (" ●" if lit else ""),
                             (a[0] + _OV_NAME_DX, a[1] - 6),
                             c, _OV_FONT_PX, h)
    return img




