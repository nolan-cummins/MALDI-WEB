"""Full-rate line-gate and notebook-derived spatial array trackers."""
from __future__ import annotations
from collections import deque
from dataclasses import dataclass, field
import threading, time
import cv2
import numpy as np

from . import timings


def _bresenham_line(start, end):
    x0, y0 = start; x1, y1 = end; points = []
    dx, dy = abs(x1-x0), abs(y1-y0)
    sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
    err = dx-dy
    while True:
        points.append((x0, y0))
        if x0 == x1 and y0 == y1: break
        e2 = 2*err
        if e2 > -dy: err -= dy; x0 += sx
        if e2 < dx: err += dx; y0 += sy
    return points


def _runs(active: np.ndarray):
    padded = np.pad(active.astype(np.int8), (1, 1))
    edges = np.flatnonzero(np.diff(padded))
    return list(zip(edges[0::2].tolist(), edges[1::2].tolist()))


def _edge_pairs(signal, threshold, inverted, length):
    """Droplets as (entry, exit) threshold crossings of the rectified profile.

    A droplet is the pair of edges that bound it: the trace crosses the
    threshold on the way in and again on the way out, and the distance between
    those two crossings IS its size. Reading the crossings directly is what
    fixes the overcount this replaced.

    The old detector ran `_runs` over a binarized profile and counted one
    droplet per sub-threshold RUN, then tried to decide which runs were the same
    physical droplet by matching them against the previous frame. A real droplet
    has ragged shoulders, so one dip produced several runs; most failed to match
    (the forward-advance guard rejected them, the gap-bridge cap rejected the
    rest), and every orphan coasted out and counted on its own. Measured 31
    counts for one droplet.

    Here a single dip produces exactly one pair: the pairs come from the
    EXCURSIONS (maximal stretches on the droplet side of the threshold), not
    from individual crossings, so the pair is bounded by the outermost crossing
    on each side. No history is needed to answer "is this the same droplet" --
    the answer is inside the frame.

    Crossings are sub-pixel (linear interpolation between the straddling
    samples), so size does not quantise to whole columns the way run indices did.

    A shoulder that jitters back across the threshold is a separate excursion and
    would read as a second pair. That is deliberate and is the reason the
    operator can see the fix: the threshold is on the plot, and setting it clear
    of the shoulder noise is the whole remedy. There is no hidden smoothing or
    hysteresis here to disagree with what is drawn.

    `inverted` only decides which side of the threshold counts as a droplet; the
    pair is always reported in left-to-right order, so `width` is positive
    either way. A pair with no partner is dropped, which is what makes counting
    on completion exact: a droplet is only ever reported once both of its edges
    are inside the channel, so its width never needs clipping or averaging.

    Returns a list of dicts: {"fall", "rise", "width"} in profile columns.
    """
    crossings = _crossings(signal, threshold, inverted, length)
    # Each maximal on-the-droplet-side stretch is bounded by the crossing that
    # entered it and the crossing that left it -- one pair per excursion.
    pairs = []
    for i in range(len(crossings) - 1):
        (pos, entered), (npos, left) = crossings[i], crossings[i + 1]
        if not entered or left: continue    # not a full entry->exit excursion
        width = npos - pos
        if not _is_droplet_span(width, length): continue
        pairs.append({"fall": round(float(pos), 2), "rise": round(float(npos), 2),
                      "width": round(float(width), 2)})
    return pairs


def _crossings(signal, threshold, inverted, length):
    """Every threshold crossing of the profile as (position, entered).

    `entered` is True where the trace moves ONTO the droplet side (a droplet's
    leading edge, "fall") and False where it leaves it (trailing edge, "rise").
    Sub-pixel, by linear interpolation between the straddling samples.
    """
    if signal is None or length <= 1: return []
    sig = np.asarray(signal, dtype=np.float32)
    if sig.size != length: return []
    th = float(threshold)
    # `below` is the "dip" side: a droplet is darker than the surrounding
    # liquid, so a non-inverted tracker looks for stretches BELOW the
    # threshold and an inverted one for stretches above it.
    droplet_side = (sig >= th) if inverted else (sig < th)
    padded = np.concatenate(([droplet_side[0]], droplet_side, [droplet_side[-1]]))
    # A change in `droplet_side` is a crossing; `padded[idx + 1]` is the side
    # the signal moved ONTO, so True means it is now on the droplet side (a
    # fall) and False that it has left it (a rise). The ends are padded with
    # their own first/last value, so a change is never reported at index 0 or
    # past the end: a droplet running off either end of the channel stays
    # unpaired instead of being measured against the channel wall.
    changes = np.flatnonzero(padded[1:] != padded[:-1])
    crossings = []
    for idx in changes:
        # A change at the very last sample has no following sample to interpolate
        # against, so it falls back to that sample's own position. The crossing
        # itself is still real and is reported; only the sub-pixel refinement is
        # unavailable at the end of the channel.
        hi = sig[idx + 1] if idx + 1 < sig.size else sig[idx]
        lo = sig[idx]
        frac = 0.0 if hi == lo else (th - lo) / (hi - lo)
        crossings.append((idx + float(np.clip(frac, 0.0, 1.0)), bool(padded[idx + 1])))
    return crossings


def _open_spans(crossings, length):
    """Droplets that run off an end of the array: one edge in view, not two.

    Partial-detection mode only. A trace that starts on the droplet side has a
    droplet hanging off the START (its first crossing is a trailing edge); one
    that ends on it has a droplet hanging off the END (last crossing a leading
    edge). They are drawn so the operator can see the plug, but never measured
    as a width: the edge that would bound them is outside the array.
    """
    out = []
    if not crossings:
        return out
    pos, entered = crossings[0]
    if not entered and pos >= MIN_DROPLET_FRACTION * length:
        out.append({"fall": None, "rise": round(float(pos), 2), "partial": True})
    pos, entered = crossings[-1]
    if entered and (length - 1 - pos) >= MIN_DROPLET_FRACTION * length:
        out.append({"fall": round(float(pos), 2), "rise": None, "partial": True})
    return out


# ── Channel wall detection (from main-contour.ipynb cell 0) ──────────────
# The notebook is rotation-invariant: it never assumes the channel is
# horizontal, and it never treats the drawn line as the channel boundary. It
# thresholds adaptively, takes a THICK band around the start->end centreline,
# reduces every contour in that band to the two LONG sides of its min-area rect,
# and picks the pair bracketing the bright run found by walking the centreline.
#
# The long sides matter. An earlier version reduced each contour to every edge
# of an approxPolyDP polygon and took whichever edge sat nearest each drawn gate
# endpoint. Those edges are short fragments of one large contour, anchored far
# from the gate, so projecting them as infinite lines onto the gate midpoint
# amplified their slope error: the same 33px channel came out 66px wide at the
# start gate and 42px at the end. Long sides are ~600px spans of the channel
# itself, so the projection is well conditioned and the two gates agree.
WALL_BLUR = 17
WALL_ADAPT_AREA = 21
WALL_ADAPT_C = -5
WALL_THICKNESS = 300
# P7B fix: how much wider than the operator's own gate a detected channel may
# be before it is refused. The gates say where along the channel to look; a
# detection many times their length is not a channel, it is the corridor.
# Without a bound, one bad frame permanently redefines the ROI and every
# later recalibrate measures against the inflated geometry.
WALL_MAX_WIDTH_FACTOR = 4.0
# A contour whose perimeter is under this is a speck of noise, not a wall.
WALL_MIN_SEGMENT = 6.0
# Half-width of the averaging window the notebook walks the centreline with.
WALL_RUN_KERNEL = 2
# A droplet must be matched across at least this many frames before its
# departure counts. One-frame threshold flicker is noise, not a droplet.
# P24: the widest gap (px) that still counts as one droplet moving rather
# than a new one appearing. Bounds the sub-width overcount so two separate
# droplets close together are not merged: measured 80 px merged into a
# single count without it.
# P25: how many frames a vanished edge pair is remembered for, so a droplet
# that flickers out of the profile is still recognised as the same one when it
# returns instead of being counted again. Carries identity only.
_COAST_FRAMES = 3
GAP_BRIDGE_LIMIT = 24.0
# How many consecutive frames a droplet may vanish from the profile and still be
# the same droplet when it returns. Without this, a momentary drop in contrast
# splits one passage into two, and the counter reports the droplet twice.


class _EdgeTracks:
    """Velocity from each threshold crossing followed over many frames.

    A droplet's two edges are tracked on their own, and an edge's velocity is
    the least-squares slope of its position against time over its recent
    samples. Differencing consecutive frames, which this replaces, has two
    faults that grow with the frame rate. The noise in one edge position (a
    fraction of a pixel) is divided by a frame interval of a few milliseconds,
    and keeping only the forward steps turns that noise into a bias. A fit over
    N frames cuts the noise by roughly N^1.5 and keeps the zero-mean noise.

    Edges are matched to the position the track predicts for this frame, so a
    fast droplet that moves further than its own width per frame is still
    followed. A track that has seen no edge for _COAST_FRAMES frames is over;
    its final velocity joins the run's per-droplet-edge speeds, one entry each,
    so a slow droplet does not outweigh a fast one by being in view longer.
    Only forward (start -> end) motion that actually travelled is reported.
    """
    WINDOW = 48                # samples the live fit looks back over
    MIN_SAMPLES = 3            # fewer is noise ...
    MIN_FAST_PX = 4.0          # ... unless the edge moved far enough to be sure
    MIN_TRAVEL_PX = 1.0        # a track that never moved is not a droplet in flow
    BACK_TOL_PX = 1.0          # sub-pixel jitter may step an edge slightly back
    END_MARGIN_PX = 3.0        # crossings this close to either end are not trusted:
                               # the warp is clamped there, so they read fast

    def __init__(self):
        self.reset()

    def reset(self):
        self.tracks: list[dict] = []
        self.finished: deque = deque(maxlen=200_000)     # (speed, weight)
        self._sum = 0.0                                  # sum of speed * weight
        self._weight = 0.0
        self._last_t: float | None = None

    @staticmethod
    def _slope(track):
        n = len(track["t"])
        if n < 2:
            return None
        t = np.fromiter(track["t"], float, n)
        x = np.fromiter(track["x"], float, n)
        t -= t.mean()
        denom = float(np.dot(t, t))
        if denom <= 0.0:
            return None
        return float(np.dot(t, x - x.mean()) / denom)

    def _usable(self, track):
        """(speed, weight) if the track is a real forward measurement, else None.

        The weight is the inverse variance of the slope, sum((t - mean t)^2):
        a track that spans more time pins the speed down far better than three
        frames of one, and the mean should say so.
        """
        n = len(track["t"])
        travel = track["x"][-1] - track["x"][0]
        enough = n >= self.MIN_SAMPLES or (n == 2 and travel >= self.MIN_FAST_PX)
        if not enough or travel < self.MIN_TRAVEL_PX:
            return None
        t = np.fromiter(track["t"], float, n)
        x = np.fromiter(track["x"], float, n)
        t -= t.mean()
        weight = float(np.dot(t, t))
        if weight <= 0.0:
            return None
        v = float(np.dot(t, x - x.mean()) / weight)
        return (v, weight) if v > 0.0 else None

    def update(self, crossings, t, length):
        """Advance every track with this frame's crossings; return live speeds."""
        if self._last_t is not None and t <= self._last_t:
            return self.live_speeds()           # a repeated or earlier stamp tells nothing
        self._last_t = t
        reach = max(GAP_BRIDGE_LIMIT, 0.25 * float(length))
        margin = self.END_MARGIN_PX
        crossings = [(pos, k) for pos, k in crossings if margin <= pos <= length - 1 - margin]
        taken_c, taken_t = set(), set()
        for kind in (True, False):
            cs = [(i, pos) for i, (pos, k) in enumerate(crossings) if k == kind]
            ts = [(j, tr) for j, tr in enumerate(self.tracks) if tr["kind"] == kind]
            cand = []
            for i, pos in cs:
                for j, tr in ts:
                    last = tr["x"][-1]
                    v = tr["v"]
                    if v is None:
                        lo, hi, pred = last - self.BACK_TOL_PX, last + reach, last
                    else:
                        pred = last + v * (t - tr["t"][-1])
                        tol = 2.0 + 0.3 * abs(pred - last)
                        lo, hi = pred - tol, pred + tol
                    if lo <= pos <= hi:
                        cand.append((abs(pos - pred), i, j))
            for _, i, j in sorted(cand):
                if i in taken_c or j in taken_t:
                    continue
                taken_c.add(i); taken_t.add(j)
                tr = self.tracks[j]
                tr["t"].append(t); tr["x"].append(float(crossings[i][0])); tr["missed"] = 0
                tr["v"] = self._slope(tr) if len(tr["t"]) >= 2 else None
        for i, (pos, kind) in enumerate(crossings):
            if i not in taken_c:
                self.tracks.append({"kind": kind, "v": None, "missed": 0,
                                    "t": deque([t], maxlen=self.WINDOW),
                                    "x": deque([float(pos)], maxlen=self.WINDOW)})
        keep = []
        for j, tr in enumerate(self.tracks):
            if j not in taken_t and tr["t"][-1] != t:
                tr["missed"] += 1
                if tr["missed"] > _COAST_FRAMES:
                    self._finish(tr)
                    continue
            keep.append(tr)
        self.tracks = keep
        return self.live_speeds()

    def _finish(self, track):
        got = self._usable(track)
        if got is not None:
            if len(self.finished) == self.finished.maxlen:
                v0, w0 = self.finished[0]           # the deque is about to drop it
                self._sum -= v0 * w0
                self._weight -= w0
            self.finished.append(got)
            self._sum += got[0] * got[1]
            self._weight += got[1]

    def live_speeds(self):
        out = []
        for tr in self.tracks:
            if tr["missed"] == 0:
                got = self._usable(tr)
                if got is not None:
                    out.append(got[0])
        return out

    def mean(self):
        """The run's mean speed, finished tracks plus live ones, weighted by how
        well each is measured. Cheap enough for the live readout every frame."""
        total, weight = self._sum, self._weight
        for tr in self.tracks:
            got = self._usable(tr)
            if got is not None:
                total += got[0] * got[1]; weight += got[1]
        return total / weight if weight > 0 else None


def _segment_distance(segment, point):
    """Signed point-to-segment distance, via the notebook's pointPolygonTest."""
    (x0, y0), (x1, y1) = segment
    contour = np.float32([[[x0, y0], [x1, y1]]])
    return abs(cv2.pointPolygonTest(contour, (float(point[0]), float(point[1])), True))


def _long_sides(contour):
    """The two long sides of a contour's min-area rect, as line segments.

    A min-area rect has two long sides and two short ones, and the long pair is
    what runs along a channel. Comparing the short sides' lengths is the
    notebook's way of telling them apart, and it is orientation-independent.
    """
    box = np.array(cv2.boxPoints(cv2.minAreaRect(contour))).astype(int)
    p0, p1, p2, p3 = box
    if np.sum((p0 - p1) ** 2) > np.sum((p1 - p2) ** 2):
        return [((int(p0[0]), int(p0[1])), (int(p1[0]), int(p1[1]))),
                ((int(p2[0]), int(p2[1])), (int(p3[0]), int(p3[1])))]
    return [((int(p1[0]), int(p1[1])), (int(p2[0]), int(p2[1]))),
            ((int(p3[0]), int(p3[1])), (int(p0[0]), int(p0[1])))]


def _channel_run(thresholded, start_mid, end_mid):
    """First and last bright point along the start->end centreline.

    The notebook walks the centreline with a small averaging window and records
    where the bright run starts and stops. Those two points are what identify
    which long side is the entry wall and which is the exit wall; the run length
    is the channel's extent along the flow, not its thickness.
    """
    points = _bresenham_line(tuple(int(round(v)) for v in start_mid),
                             tuple(int(round(v)) for v in end_mid))
    k = WALL_RUN_KERNEL
    entry = exit_ = None
    for point in points:
        x, y = point
        patch = thresholded[max(0, y - k):y + k + 1, max(0, x - k):x + k + 1]
        if patch.size and float(patch.mean()) >= 127:
            if entry is None:
                entry = point
            exit_ = point
        elif entry is not None:
            break
    if entry is None or exit_ is None:
        return None
    return np.array(entry, float), np.array(exit_, float)


def _span_to_rows(span: float) -> int:
    """Pixel rows covered by a corner-to-corner span.

    The wall corners are the FIRST and LAST channel rows, so the distance
    between them is one LESS than the number of rows they enclose. Sizing the
    rectified strip from the raw distance dropped a row off the channel: a
    20-row channel became 19, which cost a droplet one row of its own extent
    (10 of 19 instead of 10 of 20) and pushed it over the 0.5 decision
    boundary, so a real droplet was scored as "not oil" and never detected.
    """
    return max(2, int(round(span)) + 1)


def _line_intersect(p1, d1, p2, d2):
    denominator = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(denominator) < 1e-9:
        return None                       # parallel: no corner to report
    t = ((p2[0] - p1[0]) * d2[1] - (p2[1] - p1[1]) * d2[0]) / denominator
    return (p1[0] + t * d1[0], p1[1] + t * d1[1])


def _as_line(segment):
    (x0, y0), (x1, y1) = segment
    norm = np.hypot(x1 - x0, y1 - y0)
    if norm < 1e-6:
        return None
    return ((float(x0), float(y0)),
            ((x1 - x0) / norm, (y1 - y0) / norm))


def _line_hit(line, origin, direction):
    """Where `line` (a (point, unit-direction) pair) meets the ray
    `origin + t*direction`. None when the two are parallel.

    Solved by crossing both sides of  t*dir - s*along = point - origin  with
    `along`, which cancels `s` and leaves t = cross(delta, along) / cross(dir,
    along). Crossing with `dir` instead does not cancel anything and silently
    returns a point that is not on either line.
    """
    point, along = line
    denom = direction[0] * along[1] - direction[1] * along[0]
    if abs(denom) < 1e-9: return None
    delta = (point[0] - origin[0], point[1] - origin[1])
    t = (delta[0] * along[1] - delta[1] * along[0]) / denom
    return (origin[0] + t * direction[0], origin[1] + t * direction[1])


def _wall_corners_at(walls, point, flow, max_len=float("inf")):
    """Where each wall crosses the perpendicular to the flow through `point`.

    Returns the two wall-hit points, or None when the walls are parallel to
    that perpendicular. This is the array's own measurement (see
    _corners_from_walls) reused: the walls are long spans of the channel, so
    slicing them with a perpendicular to the flow is well conditioned. Slicing
    two short contour fragments instead was measured at 66px at one gate and
    42px at the other for the same 33px channel.

    The POINTS matter, not just their distance: a gate has to be laid out
    across the flow, so callers need where the walls are, not how far apart.

    A wall that has drifted parallel to the flow would meet the perpendicular at
    infinity, so its length grows without bound -- a bad fit is silently
    enormous rather than obviously wrong. Any corner further than `max_len` from
    `point` is that case, and the fit is refused (leaving the gate as drawn)
    instead of writing coordinates thousands of pixels off the frame.
    """
    flow = np.asarray(flow, float)
    norm = np.linalg.norm(flow)
    if norm < 1e-6: return None
    across = np.array([-flow[1] / norm, flow[0] / norm])
    first = _line_hit(walls["first"], point, across)
    second = _line_hit(walls["second"], point, across)
    if first is None or second is None: return None
    max_len = float(max_len)
    for hit in (first, second):
        if np.hypot(hit[0] - point[0], hit[1] - point[1]) > max_len:
            return None
    return first, second


def _wall_span_at(walls, point, flow):
    """Distance between the two walls, measured across the flow at `point`."""
    corners = _wall_corners_at(walls, point, flow)
    if corners is None: return None
    first, second = corners
    return float(np.hypot(first[0] - second[0], first[1] - second[1]))


# The profile fit samples the corridor in blocks of this many columns, and
# keeps a wall only when at least this share of the blocks agree on it.
WALL_PROFILE_BLOCK = 8
WALL_PROFILE_MIN_VALID = 0.6
# A channel needs at least this much grey contrast inside the corridor to be
# told from its surroundings at all.
WALL_PROFILE_MIN_CONTRAST = 25


def _robust_line(x, y, tol=2.0):
    """Least-squares line y = a*x + b that ignores outliers, or None.

    A stub, a droplet hanging off the channel or a blob on one wall moves a few
    samples a long way; refitting on the samples within `tol` of the line (or
    2.5x their median residual) discards them without a RANSAC's randomness.
    """
    keep = np.ones(len(x), bool)
    for _ in range(5):
        if keep.sum() < 3:
            return None
        a, b = np.polyfit(x[keep], y[keep], 1)
        res = np.abs(y - (a * x + b))
        limit = max(tol, 2.5 * float(np.median(res[keep])))
        now = res <= limit
        if (now == keep).all():
            break
        keep = now
    return float(a), float(b), keep


def _detect_walls_profile(gray, start_mid, end_mid, max_width=None, negate=False,
                          reach=None, dbg=None, tag="profile"):
    """The two channel walls from cross-section profiles, or None.

    The contour method needs the drawn start->end centreline to already lie
    inside the channel, and it binarises with a 21 px local window, so it keeps
    only a thin ring at each edge of a channel wider than that and merges any
    stub or droplet touching the channel into one contour whose rectangle is
    several channel widths tall. Measured on a clean 58 px white channel with a
    stub beside it: a miss when the gates were drawn low, and 140 px when they
    were not.

    This asks the question directly. The corridor from start to end is
    rectified into a strip (columns along the flow, rows across it), a global
    Otsu threshold separates channel from surroundings, and in each block of
    columns the longest bright run is the channel. Its top and bottom edges,
    fitted robustly along the corridor, are the walls. Because the strip is
    wide enough to hold the whole gate, it does not matter where across the
    channel the operator drew the centreline.

    `reach` is the half-width of the strip (px): the gate length, which spans
    the channel by construction.
    """
    start = np.asarray(start_mid, float)
    end = np.asarray(end_mid, float)
    axis = end - start
    length = float(np.linalg.norm(axis))
    if length < 8:
        _note(dbg, f"{tag}: the gates are too close together to measure a channel between them")
        return None
    u = axis / length
    n = np.array([-u[1], u[0]])
    half = int(round(min(max(float(reach or 0), 20.0), 400.0)))
    cols, rows = int(round(length)) + 1, 2 * half + 1
    origin = start - n * half
    prof = None
    if dbg is not None:
        # The strip the fit looked in, so a channel that lies outside it is
        # visible as such.
        prof = {"tag": tag, "tops": [], "bots": [],
                "strip": [[float(v) for v in (origin + u * c + n * r)]
                          for c, r in ((0, 0), (cols, 0), (cols, rows), (0, rows))]}
        dbg.setdefault("profiles", []).append(prof)
    matrix = np.array([[u[0], n[0], origin[0]], [u[1], n[1], origin[1]]], np.float64)
    strip = cv2.warpAffine(gray, matrix, (cols, rows),
                           flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                           borderMode=cv2.BORDER_REPLICATE)
    if strip.dtype == np.uint16:
        strip = np.clip(strip.astype(np.float32) * (255.0 / 4095.0), 0, 255).astype(np.uint8)
    elif strip.dtype != np.uint8:
        strip = strip.astype(np.uint8)
    if negate:
        strip = cv2.bitwise_not(strip)
    strip = cv2.GaussianBlur(strip, (5, 5), 0)
    lo, hi = np.percentile(strip, (2, 98))
    if hi - lo < WALL_PROFILE_MIN_CONTRAST:
        _note(dbg, f"{tag}: too little contrast in the corridor ({hi - lo:.0f} grey levels "
                   f"between its darkest and brightest, {WALL_PROFILE_MIN_CONTRAST} needed)")
        return None
    _, binary = cv2.threshold(strip, 0, 1, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

    xs, tops, bots = [], [], []
    block = WALL_PROFILE_BLOCK
    for c0 in range(0, cols - block + 1, block):
        bright = binary[:, c0:c0 + block].mean(axis=1) > 0.5
        if not bright.any():
            continue
        edges = np.flatnonzero(np.diff(np.concatenate(([0], bright.view(np.int8), [0]))))
        # A run that reaches the strip's edge is not bounded by a wall inside
        # it: that is the surroundings (a lit background, say), not the
        # channel, so it is set aside before the longest is chosen.
        runs = [(a, b) for a, b in zip(edges[::2], edges[1::2])    # [start, stop)
                if a > 0 and b < rows and b - a >= 4]
        if not runs:
            continue
        top, bot = max(runs, key=lambda r: r[1] - r[0])
        xs.append(c0 + block / 2.0); tops.append(float(top)); bots.append(float(bot - 1))
    if len(xs) < max(3, WALL_PROFILE_MIN_VALID * (cols // block)):
        _note(dbg, f"{tag}: a bounded bright channel was found in only {len(xs)} of "
                   f"{cols // block} column blocks (the channel may run outside the strip, "
                   f"or be the same brightness as its surroundings)")
        return None
    xs, tops, bots = np.array(xs), np.array(tops), np.array(bots)
    # Where a dark droplet fills the channel, the longest bright run in a block
    # is only the thin film of liquid beside it. Those blocks are far shorter
    # than the typical one, so drop them rather than let them pull a wall in.
    # The upper quartile is the reference: it stays the open channel unless
    # droplets cover three quarters of the corridor.
    run_len = bots - tops + 1
    typical = np.percentile(run_len, 75)
    full = run_len >= 0.75 * typical
    xs, tops, bots = xs[full], tops[full], bots[full]
    if len(xs) < max(3, WALL_PROFILE_MIN_VALID * (cols // block) * 0.5):
        _note(dbg, f"{tag}: too few blocks look like the open channel (droplets or plugs fill "
                   f"most of the corridor)")
        return None
    fits = [_robust_line(xs, tops), _robust_line(xs, bots)]
    if prof is not None:
        for k, (ys, fit) in enumerate(((tops, fits[0]), (bots, fits[1]))):
            inl = fit[2] if fit else np.zeros(len(xs), bool)
            prof["tops" if k == 0 else "bots"] = [
                [*(float(v) for v in (origin + u * c + n * r)), bool(i)]
                for c, r, i in zip(xs[::2], ys[::2], inl[::2])]
    if any(f is None for f in fits):
        _note(dbg, f"{tag}: a wall's edge points were too scattered to fit a line")
        return None
    if any(f[2].sum() < WALL_PROFILE_MIN_VALID * len(xs) for f in fits):
        _note(dbg, f"{tag}: the channel's edge is not a straight line along the corridor "
                   f"(too many edge points disagree)")
        return None
    mid_c = cols / 2.0
    width = (fits[1][0] * mid_c + fits[1][1]) - (fits[0][0] * mid_c + fits[0][1])
    if width < 4 or (max_width and width > max_width):
        _note(dbg, f"{tag}: fitted channel is {width:.0f} px wide, outside the credible "
                   f"4..{(max_width or 0):.0f} px for gates this long")
        return None

    lines, flow = [], np.zeros(2)
    for a, b, _ in fits:
        point = origin + u * mid_c + n * (a * mid_c + b)
        direction = u + a * n
        direction = direction / np.linalg.norm(direction)
        lines.append(((float(point[0]), float(point[1])),
                      (float(direction[0]), float(direction[1]))))
        flow += direction
    return lines[0], lines[1], flow / np.linalg.norm(flow)


def _detect_walls(gray, start_mid, end_mid, max_width=None, inverted=False, reach=None,
                  dbg=None):
    """The two channel walls, as (point, unit-direction) lines, plus the flow axis.

    Notebook-faithful: one band along the centreline, min-area-rect long sides,
    entry/exit from the bright run. Returns None when the channel cannot be
    found, so the caller can fall back to the drawn gates.

    P7B removed the blur and the adaptive threshold from this function on the
    theory that the filter chain already thresholds the frame. That theory is
    false unless the operator has a threshold filter switched ON, and with none
    enabled `cv2.findContours` sees a GREY image -- where every non-zero pixel
    counts as foreground -- so the whole lit region inside the corridor merges
    into one blob whose long sides span the corridor itself. Measured on
    recordings/test.mkv: the operator had drawn a 24 px gate and detection
    returned a 301 px channel, 451 contours instead of 29. Recalibrate made the
    line twelve times bigger, which is exactly what it should never be able to
    do.

    So the binarisation is back, but only where it is needed and only over the
    corridor. That is the part the old code got wrong: it thresholded all
    2.35 Mpixel to analyse a strip ~87 kpixel wide.

    `inverted` is the tracker's polarity. Walls are found as the edges of a
    BRIGHT run, which is right for dark droplets in a bright flow. A dark flow
    is ambiguous, so an inverted tracker runs both polarities and keeps the
    NARROWER detection:

      * dark channel between bright walls: the normal polarity takes in the
        bright surroundings (measured 39 px for a 20 px channel); the negated
        one is the channel itself (21 px).
      * a flow as dark as its surroundings (a thresholded frame, black except
        bright plugs): the channel is invisible, and the negated polarity finds
        the halo around the plugs (29 px, and up to 2x the plug height on a
        moving clip, which diluted the plug's mean grey below the threshold so
        nothing was ever detected); the normal one hugs the plug (25 px).

    The wrong polarity always encloses extra structure, so it is always the
    wider one. The same rule settles the contour and profile candidates of an
    array: a contour rectangle is only ever inflated by structure it should not
    have included, never shrunk below the channel.
    """
    found, tags = [], []
    for negate in ((False, True) if inverted else (False,)):
        suffix = " (inverted)" if negate else ""
        thresholded = _threshold_corridor(gray, start_mid, end_mid, negate=negate)
        walls = _walls_from_thresholded(
            thresholded, start_mid, end_mid, max_width, dbg=dbg, tag="contour" + suffix)
        if walls is not None:
            found.append(walls); tags.append("contour" + suffix)
        # An array also gets the profile fit (see _detect_walls_profile), as a
        # second candidate: the contour method can miss, or return a rectangle
        # inflated by whatever touches the channel, and either way the profile
        # fit is independent of what fooled it. `reach` is only given for
        # arrays; a line gate's synthetic scan runs ACROSS the channel, which
        # the profile fit does not model.
        if reach:
            walls = _detect_walls_profile(gray, start_mid, end_mid, max_width,
                                          negate=negate, reach=reach, dbg=dbg,
                                          tag="profile" + suffix)
            if walls is not None:
                found.append(walls); tags.append("profile" + suffix)
    mid = (np.asarray(start_mid, float) + np.asarray(end_mid, float)) / 2

    def width(walls):
        span = _wall_span_at({"first": walls[0], "second": walls[1]}, mid, walls[2])
        # A "channel" a couple of pixels wide is a degenerate rectangle, not a
        # narrower reading of the right one.
        return float("inf") if span is None or span < 4 else span
    best = min(range(len(found)), key=lambda i: width(found[i])) if found else None
    if dbg is not None:
        dbg["candidates"] = [
            {"tag": tags[i], "width": None if width(w) == float("inf") else round(width(w), 1),
             "chosen": i == best,
             "first": _wall_segment(w[0], start_mid, end_mid),
             "second": _wall_segment(w[1], start_mid, end_mid)}
            for i, w in enumerate(found)]
    if best is None:
        return None
    return found[best]


def _corridor_quad(start_mid, end_mid):
    """The rectangle the contour method looks in (the line between the gates,
    WALL_THICKNESS wide), for the debug view."""
    a, b = np.asarray(start_mid, float), np.asarray(end_mid, float)
    d = b - a
    norm = float(np.linalg.norm(d))
    if norm < 1e-6:
        return []
    n = np.array([-d[1], d[0]]) / norm * (WALL_THICKNESS / 2)
    return [[float(v) for v in p] for p in (a + n, b + n, b - n, a - n)]


def _wall_segment(line, start_mid, end_mid, margin=20.0):
    """A (point, direction) wall as the segment spanning the corridor, for drawing."""
    (px, py), (dx, dy) = line
    ts = [(m[0] - px) * dx + (m[1] - py) * dy for m in (start_mid, end_mid)]
    t0, t1 = min(ts) - margin, max(ts) + margin
    return [[float(px + dx * t0), float(py + dy * t0)], [float(px + dx * t1), float(py + dy * t1)]]


def _note(dbg, message):
    """Record why a candidate failed, for the debug view. No-op without one."""
    if dbg is not None:
        dbg.setdefault("notes", []).append(message)


def _threshold_corridor(gray, start_mid, end_mid, negate=False):
    """Binarise ONLY the strip of frame the walls are looked for in.

    Everything outside the corridor is left black, which is also what makes the
    later mask redundant -- but the mask is kept because it narrows the strip
    further, and because it is the notebook's own definition of where to look.
    """
    h, w = gray.shape[:2]
    half = WALL_THICKNESS // 2
    xs = [start_mid[0], end_mid[0]]
    ys = [start_mid[1], end_mid[1]]
    x0 = int(max(0, min(xs) - half))
    x1 = int(min(w, max(xs) + half))
    y0 = int(max(0, min(ys) - half))
    y1 = int(min(h, max(ys) + half))
    if x1 <= x0 or y1 <= y0:
        return np.zeros((h, w), np.uint8)

    strip = gray[y0:y1, x0:x1]
    out = np.zeros((h, w), np.uint8)
    if strip.dtype == np.uint16:
        # adaptiveThreshold is uint8-only. The corridor is converted at its own
        # full scale rather than shifted, so a 12-bit session thresholds on the
        # same 0..4095 range everything else in the app uses.
        strip = np.clip(strip.astype(np.float32) * (255.0 / 4095.0),
                        0, 255).astype(np.uint8)
    if negate:
        # Dark-flow channel (inverted tracker): make the channel the bright
        # side, which is what the threshold and the run walk below look for.
        strip = cv2.bitwise_not(strip)
    out[y0:y1, x0:x1] = cv2.adaptiveThreshold(
        cv2.GaussianBlur(strip, (WALL_BLUR, WALL_BLUR), 0), 255,
        cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY,
        WALL_ADAPT_AREA, WALL_ADAPT_C)
    return out


def _debug_contours(dbg, tag, contours):
    """Record what the detector saw: the outlines of the binarised corridor."""
    if dbg is None:
        return
    longest = sorted((c for c in contours if cv2.arcLength(c, True) >= WALL_MIN_SEGMENT * 2),
                     key=lambda c: -cv2.arcLength(c, True))[:30]
    dbg.setdefault("contours", []).append({"tag": tag, "polys": [
        [[int(x), int(y)] for x, y in cv2.approxPolyDP(c, 1.5, True)[:, 0, :][:150]]
        for c in longest]})


def _walls_from_thresholded(thresholded, start_mid, end_mid, max_width=None, dbg=None,
                            tag="contour"):
    """Everything _detect_walls does once the corridor is binarised.

    `max_width` rejects a detection that is implausibly wide for the geometry
    the operator drew. Recalibrate re-adopts the detected corners as the gates,
    so an unbounded detection is not merely a wrong overlay -- it permanently
    redefines where the operator's ROI is, and the next recalibrate measures
    against the inflated one. Bounding it means a bad frame can cost a
    recalibrate, never the drawing.
    """
    run = _channel_run(thresholded, start_mid, end_mid)
    if dbg is not None:
        dbg.setdefault("runs", []).append({
            "tag": tag, "entry": None if run is None else [float(v) for v in run[0]],
            "exit": None if run is None else [float(v) for v in run[1]]})
    if run is None:
        if dbg is not None:
            # The outlines are the most useful thing to see exactly when the
            # run was not found: they show what the threshold made of the frame.
            miss_mask = np.zeros(thresholded.shape[:2], np.uint8)
            cv2.line(miss_mask, tuple(int(round(v)) for v in start_mid),
                     tuple(int(round(v)) for v in end_mid), 255, WALL_THICKNESS)
            found, _ = cv2.findContours(cv2.bitwise_and(thresholded, thresholded, mask=miss_mask),
                                        cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
            _debug_contours(dbg, tag, found)
        _note(dbg, f"{tag}: no bright pixels on the line between the gates' midpoints after "
                   f"thresholding, so there is no channel to follow (the gates may not cross "
                   f"the channel, or Inverted is the wrong way round)")
        return None
    entry, exit_ = run
    mask = np.zeros(thresholded.shape[:2], np.uint8)
    cv2.line(mask, tuple(int(round(v)) for v in start_mid),
             tuple(int(round(v)) for v in end_mid), 255, WALL_THICKNESS)
    roi = cv2.bitwise_and(thresholded, thresholded, mask=mask)
    contours, _ = cv2.findContours(roi, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    _debug_contours(dbg, tag, contours)
    segments, d_entry, d_exit = [], [], []
    for contour in contours:
        if cv2.arcLength(contour, True) < WALL_MIN_SEGMENT * 2:
            continue
        for side in _long_sides(contour):
            segments.append(side)
            d_entry.append(_segment_distance(side, entry))
            d_exit.append(_segment_distance(side, exit_))
    if not segments:
        _note(dbg, f"{tag}: the thresholded corridor has no outlines long enough to be walls")
        return None
    axis = np.array(end_mid, float) - np.array(start_mid, float)
    norm = np.linalg.norm(axis)
    if norm < 4:
        return None
    axis = axis / norm

    bracketed = _walls_bracket_centreline(segments, axis, norm, start_mid)
    if bracketed is not None:
        first, second = bracketed
    else:
        # Fallback to the notebook's literal rule: the long side nearest the
        # entry point and the one nearest the exit point.
        first = _as_line(segments[int(np.argmin(d_entry))])
        second = _as_line(segments[int(np.argmin(d_exit))])
    if first is None or second is None or first == second:
        _note(dbg, f"{tag}: both walls came out as the same line (only one edge was found)")
        return None
    # boxPoints walks each rect in its own winding, so the two walls can come
    # back pointing opposite ways. Flip both onto the start->end axis before
    # averaging, or they cancel to zero and the flow direction is NaN.
    flow = np.zeros(2)
    for line in (first, second):
        direction = np.array(line[1], float)
        if float(np.dot(direction, axis)) < 0:
            direction = -direction
        flow += direction
    if float(np.linalg.norm(flow)) < 1e-9:
        return None
    flow = flow / np.linalg.norm(flow)

    # P7B fix: refuse a channel implausibly wide for what the operator drew.
    # The perpendicular distance between the two walls IS the channel width,
    # and it is compared against the drawn gate length, which is the only scale
    # the operator has given us. A real channel is narrower than the gate
    # across it; a detection several times WIDER is the corridor, not the
    # channel, and adopting it would grow the ROI on every recalibrate.
    if max_width:
        # `perp` is local to _walls_bracket_centreline; recomputed here from the
        # same unit axis rather than widening that helper's contract.
        perp = np.array([-axis[1], axis[0]])
        gap = abs(float(np.dot(np.array(first[0], float) - np.array(start_mid, float),
                               perp)))
        if gap > max_width:
            _note(dbg, f"{tag}: the outline found is {gap:.0f} px from the centreline, wider "
                       f"than the {max_width:.0f} px that gates this long allow, so it was "
                       f"taken for the surroundings and refused")
            return None
    return first, second, flow


# A candidate wall must be long enough and aligned enough with the channel to be
# a wall rather than a speck of noise or a droplet boundary.
WALL_MIN_SPAN_FRACTION = 0.25
WALL_MIN_ALIGNMENT = 0.7


def _walls_bracket_centreline(segments, axis, span, centre):
    """The pair of candidate walls that bracket the channel centreline.

    The notebook picks the long side nearest the channel entry and the one
    nearest the exit. That depends on where the bright run happens to *start*,
    and the run's first bright pixel sits nearer whichever wall it clipped
    first , so on some frames the "nearest" side is the upper wall and on others
    the lower one. When it flipped, the same side won both picks and the whole
    detection was thrown away (measured: frames 120 and 300 of test.mkv fell
    back to the drawn gates, i.e. the 57px gate length instead of the true
    33px channel).

    A wall is defined by what it does, not by where it was found: it brackets
    the channel. So take the nearest candidate on each side of the centreline.
    That is orientation-invariant and gives the same answer on every frame.
    """
    perp = np.array([-axis[1], axis[0]])
    above, below = [], []
    for side in segments:
        line = _as_line(side)
        if line is None:
            continue
        point, direction = line
        length = float(np.hypot(side[1][0] - side[0][0], side[1][1] - side[0][1]))
        if length < WALL_MIN_SPAN_FRACTION * span:
            continue
        if abs(float(np.dot(direction, axis))) < WALL_MIN_ALIGNMENT:
            continue
        # Signed offset from the centreline, not from the image origin: a wall
        # at y=470 is "above" the channel when the channel is at y=480, and the
        # origin knows nothing about that.
        offset = float(np.dot(np.array(point, float) - np.array(centre, float), perp))
        (above if offset < 0 else below).append((offset, line))
    if not above or not below:
        return None
    # Closest to the centreline on each side: the least-negative above, the
    # least-positive below.
    first = max(above, key=lambda item: item[0])[1]
    second = min(below, key=lambda item: item[0])[1]
    if first == second:
        return None
    return first, second


def _scalar_kalman(value, state, covariance, q=1e-7, r=1e-5):
    if state is None: return value, 1.0
    predicted = state; covariance += q
    gain = covariance / (covariance + r)
    return predicted + gain * (value-predicted), (1-gain)*covariance


# 1 um^3 = 1e-15 L = 1e-6 nL, so um^3/s -> nL/min is x 60 x 1e-6.
NL_MIN_PER_UM3_S = 60e-6

# Ellipse area = pi x a x b with semi-axes a, b = width/2, depth/2, so pi/4 x width x depth.
CROSS_SECTION_FACTOR = float(np.pi / 4.0)


def _positive(value):
    """A finite number > 0 as a float, else None (blank, 0, NaN, junk)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if np.isfinite(v) and v > 0 else None


def cross_section_um2(width_px, um_per_px, depth_um):
    """The channel's elliptical cross-section in um^2, or None unless known.

    The channels are semi-circular, but a depth that doesn't match half the
    width would make a true semi-circle wrong, so the cross-section is taken as
    an ELLIPSE with the width and depth as its full axes: pi/4 x width x depth.
    """
    width, scale, depth = _positive(width_px), _positive(um_per_px), _positive(depth_um)
    if None in (width, scale, depth):
        return None
    return CROSS_SECTION_FACTOR * (width * scale) * depth


def flow_rate(speed_px_s, width_px, um_per_px, depth_um):
    """Volumetric flow from a droplet velocity: velocity x cross-section.

    Velocity is in px/s and the channel width in px, both measured on the
    frame; `um_per_px` converts them and `depth_um` (which a camera cannot see,
    so the operator supplies it) completes the cross-section (see
    `cross_section_um2`). Returns None unless all four are known, never a
    partial answer.
    """
    speed, area = _positive(speed_px_s), cross_section_um2(width_px, um_per_px, depth_um)
    if speed is None or area is None:
        return None
    um3_s = speed * _positive(um_per_px) * area
    return {"flow_rate_um3_s": um3_s, "flow_rate_nl_min": um3_s * NL_MIN_PER_UM3_S}


def droplet_volume_nl(length_px, width_px, um_per_px, depth_um):
    """A droplet's volume in nL: its length along the channel x the channel's
    cross-section. Exact for a plug that fills the channel, an overestimate for
    a droplet smaller than it. None unless all four inputs are known."""
    length, area = _positive(length_px), cross_section_um2(width_px, um_per_px, depth_um)
    if length is None or area is None:
        return None
    return length * _positive(um_per_px) * area * 1e-6      # 1 um^3 = 1e-6 nL


@dataclass
class TrackerAction:
    target: str = "script"; command: str = ""; params: dict = field(default_factory=dict)
    # Off until the operator turns it on: an action that fires a script the
    # moment a tracker exists is a hazard, not a convenience.
    edge: str = "rising"; enabled: bool = False


@dataclass
class TrackerResult:
    tracker_name: str = ""; timestamp: float = 0.0; frame_idx: int = 0
    intensity_a: float = 0.0; intensity_b: float | None = None
    active: bool = False; edge_event: str | None = None
    droplet_id: int | None = None; profile: list[float] = field(default_factory=list)
    count: int = 0; speed_px_s: float = 0.0; width_px: float = 0.0


# An interval covering essentially the whole channel is not a droplet, it is a
# mis-set threshold: the profile sat on one side of the threshold from end to
# end. Drawn as a droplet box it reads as "always on", which is exactly the
# symptom. A real droplet is a local event.
MIN_DROPLET_FRACTION = 0.02
MAX_DROPLET_FRACTION = 0.95


def _is_droplet_span(span: float, length: int) -> bool:
    if length <= 0 or span < MIN_DROPLET_FRACTION * length:
        return False
    return span <= MAX_DROPLET_FRACTION * length


@dataclass
class LineGate:
    point_a: tuple = (0, 0); point_b: tuple = (0, 0); name: str = "Gate"
    inverted: bool = False; threshold: float = 128.0
    edge_trigger: str = "both"; enabled: bool = True
    _prev_active: bool = field(default=False, repr=False)
    _initialized: bool = field(default=False, repr=False)

    def as_dict(self):
        return {"point_a": list(self.point_a), "point_b": list(self.point_b), "name": self.name,
                "inverted": self.inverted, "threshold": self.threshold,
                "edge_trigger": self.edge_trigger}

    @classmethod
    def from_dict(cls, data):
        # `hysteresis` was removed from the schema; tolerate it in stored files
        # so old trackers.json still loads instead of failing the whole engine.
        return cls(name=data.get("name", "Gate"), point_a=tuple(data.get("point_a", (0, 0))),
                   point_b=tuple(data.get("point_b", (0, 0))), inverted=bool(data.get("inverted", False)),
                   threshold=float(data.get("threshold", 128)),
                   edge_trigger=data.get("edge_trigger", "both"))

    def _pixels(self):
        # Bresenham needs ints. The Ax/Ay spin boxes accept fractional input, and
        # a float coordinate used to propagate into gray[y, x] and raise.
        return _bresenham_line(tuple(int(round(v)) for v in self.point_a),
                               tuple(int(round(v)) for v in self.point_b))

    def mean_intensity(self, gray):
        """Mean grey along the gate, or None when the gate samples nothing.

        None, not 0.0. A gate that lies outside the frame yields an empty pixel
        list, and 0.0 is the darkest possible reading , indistinguishable from
        "the channel went black". That produced a spurious falling+rising edge
        pair on every out-of-frame frame: the intensity history showed an
        isolated 0.0 spike sitting in an otherwise steady ~106 signal, and the
        detector counted two crossings that never happened. A caller that skips
        None keeps the state machine still; a caller that treats it as 0.0 does
        not.
        """
        h, w = gray.shape[:2]
        values = [float(gray[y, x]) for x, y in self._pixels() if 0 <= x < w and 0 <= y < h]
        return float(np.mean(values)) if values else None

    def is_active(self, intensity):
        """First call establishes the baseline state instead of firing an edge."""
        if not self._initialized:
            self._prev_active = self.is_active_value(intensity)
            self._initialized = True
            return self._prev_active
        return self.is_active_value(intensity)

    def is_active_value(self, intensity):
        if self.inverted:
            return intensity < self.threshold
        return intensity > self.threshold

    def detect_edge(self, active):
        previous, self._prev_active = self._prev_active, active
        if active and not previous: return "rising"
        if not active and previous: return "falling"
        return None

    def reset_state(self):
        self._prev_active = False; self._initialized = False


# A square-wave tracker's settings: (default, lowest, highest).
WAVE = {"amplitude": (100.0, 0.0, 65535.0), "offset": (128.0, 0.0, 65535.0),
        "period_ms": (1000.0, 20.0, 3_600_000.0), "duty_pct": (50.0, 1.0, 99.0),
        "noise": (0.0, 0.0, 65535.0)}


def clean_wave(raw) -> dict:
    out = {}
    for key, (default, lo, hi) in WAVE.items():
        value = float((raw or {}).get(key, default))
        if not lo <= value <= hi:            # a NaN fails this too
            raise ValueError(f"square wave {key} must be {lo:g} to {hi:g}")
        out[key] = value
    return out


@dataclass
class ChannelTracker:
    name: str = "Tracker"; type: str = "gate"; gates: list[LineGate] = field(default_factory=list)
    actions: list[TrackerAction] = field(default_factory=list); color: tuple = (255, 40, 40)
    enabled: bool = True; start_gate: LineGate | None = None; end_gate: LineGate | None = None
    threshold: float = 128.0; inverted: bool = False
    # type "square" only: a made-up signal in place of the grey under the gate
    # (see clean_wave). Its one gate holds the threshold and is never drawn.
    wave: dict | None = None
    length_tolerance: float = 0.03
    # Partial-detection mode, for droplets/plugs LONGER than the array. A plug
    # that never has both edges inside the array is never a complete pair, so
    # it is never counted. With this on, counting moves to the START gate: a
    # falling edge (leading) followed by a rising edge (trailing) is one
    # detection, and a falling followed by another falling discards the first.
    # Speed comes from single edges moving along the array, and size from
    # speed x the time the plug took to pass the gate.
    allow_partial: bool = False
    # Channel depth in um. A camera sees width and length but not depth, so the
    # operator provides it; it is saved with the tracker and with every
    # recording. Together with the gate length (the channel width) and the
    # objective's um/px it turns droplet velocity into a flow rate.
    depth_um: float | None = None
    # The objective's um/px, pushed in by TrackerEngine.set_um_per_px. A system
    # setting, so it is deliberately not part of as_dict().
    um_per_px: float | None = field(default=None, repr=False)
    _intensity_history: deque = field(default_factory=lambda: deque(maxlen=500), repr=False)
    _edge_history: deque = field(default_factory=lambda: deque(maxlen=500), repr=False)
    _profile: list[float] = field(default_factory=list, repr=False)
    # Mean grey of the same rectified strip, kept only so Otsu has a real grey
    # histogram to split. Detection uses _profile (a 0..1 liquid fraction).
    _raw_profile: list[float] | None = field(default=None, repr=False)
    _quad: list[list[float]] = field(default_factory=list, repr=False)
    _contours: list[dict] = field(default_factory=list, repr=False)
    _wall_cache: dict | None = field(default=None, repr=False)
    _wall_cache_key: tuple | None = field(default=None, repr=False)
    # What the last detection saw and why each method succeeded or failed, for
    # the "Show wall detection" view. Written once per geometry, with the cache.
    _wall_debug: dict | None = field(default=None, repr=False)
    _wall_detections: int = field(default=0, repr=False)
    # P7B: the geometry a wall miss was already reported for, so a permanent
    # miss logs one line rather than one per frame. Cleared by _invalidate_walls.
    _wall_miss_reported: tuple | None = field(default=None, repr=False)
    # The last geometry problem reported (a degenerate or twisted gate pair),
    # so a bad drawing logs once rather than once per frame.
    _geometry_reported: tuple | None = field(default=None, repr=False)
    # P25: last frame's (fall, rise) edge pairs, each carrying a `counted`
    # flag. This is the ONLY cross-frame state the detector keeps: just enough
    # to measure speed and to count a droplet once. It replaced a pool of
    # tracked intervals that existed only to answer the same question, and
    # whose per-interval departure count multiplied one droplet into 31.
    _prev_pairs: list[dict] = field(default_factory=list, repr=False)
    _live_pairs: list[dict] = field(default_factory=list, repr=False)
    _edges: list[dict] = field(default_factory=list, repr=False)
    _next_droplet_id: int = field(default=1, repr=False)
    _emitted: deque = field(default_factory=lambda: deque(maxlen=256), repr=False)
    _count: int = field(default=0, repr=False)
    _speed: float = field(default=0.0, repr=False)
    _width: float = field(default=0.0, repr=False)
    _last_edge: str | None = field(default=None, repr=False)
    _last_edge_at: float = field(default=0.0, repr=False)
    # P24: WHICH gate fired. The array's start and end are separate crossings,
    # and without this the UI had no way to light one without the other.
    _last_edge_gate: str | None = field(default=None, repr=False)
    _prev_active: bool = field(default=False, repr=False)
    _last_result: TrackerResult | None = field(default=None, repr=False)
    _sample_total: int = field(default=0, repr=False)
    # Per-RUN samples, cleared by reset_state(). `_width` and `_speed` above are
    # the LATEST droplet only; a characterisation run needs the mean over every
    # droplet since the reset, so each counted width and each measured advance
    # is kept here. Bounded so a tracker left running for days cannot grow
    # without limit; at a few hundred droplets/s that is still minutes of data.
    _run_widths: deque = field(default_factory=lambda: deque(maxlen=200_000), repr=False)
    # Velocity: each threshold crossing followed over many frames (see
    # _EdgeTracks). `_inst_speeds` is the (time, speed) trace of the live
    # estimate, which partial mode reads back to size a plug.
    _edge_tracks: _EdgeTracks = field(default_factory=_EdgeTracks, repr=False)
    _inst_speeds: deque = field(default_factory=lambda: deque(maxlen=4096), repr=False)
    # The run's time window, from the tracker's own frame timestamps, and the
    # droplets that ARRIVED inside it. Droplets already in the channel on the
    # first frame after a reset are counted at once (they complete on that
    # frame), so dividing the total count by the window overstates the rate by
    # however many the channel holds. `_run_arrivals` leaves them out.
    _run_t0: float | None = field(default=None, repr=False)
    _run_t_last: float | None = field(default=None, repr=False)
    _run_arrivals: int = field(default=0, repr=False)
    # Partial mode: the open leading edge at the start gate (its timestamp and
    # how many speed samples existed then), edges thrown away by the pairing
    # rule, the per-detection size estimates, and last frame's crossings for
    # single-edge speed.
    _pend_fall: tuple | None = field(default=None, repr=False)
    _partial_discards: int = field(default=0, repr=False)
    _run_est_sizes: deque = field(default_factory=lambda: deque(maxlen=200_000), repr=False)
    # When each arrival happened, for the inter-arrival frequency.
    _run_arrival_ts: deque = field(default_factory=lambda: deque(maxlen=200_000), repr=False)
    _live_partials: list = field(default_factory=list, repr=False)

    def __post_init__(self):
        self.depth_um = _positive(self.depth_um)
        if self.type == "array":
            if self.start_gate is None: self.start_gate = LineGate(name="Start", threshold=self.threshold, inverted=self.inverted)
            if self.end_gate is None: self.end_gate = LineGate(name="End", threshold=self.threshold, inverted=self.inverted)
            for gate in (self.start_gate, self.end_gate):
                gate.threshold, gate.inverted = self.threshold, self.inverted

    @property
    def last_result(self): return self._last_result

    def _action_accepts(self, edge):
        return any(action.enabled and action.edge in (edge, "both") for action in self.actions)

    def _adopt_channel_corners(self, corners) -> None:
        """Make the gates BE the fitted channel edges (the explicit Fit action).

        Fitting is the one time the operator's drawn gates are rewritten: they
        become the quad's own start and end edges, so the red gate lines and the
        blue channel outline agree and the next fit starts from the fitted
        channel. Nothing else ever moves a gate.
        """
        if self.type != "array" or not (self.start_gate and self.end_gate):
            return
        # quad order is [start_a, start_b, end_b, end_a]
        self.start_gate.point_a = (float(corners[0][0]), float(corners[0][1]))
        self.start_gate.point_b = (float(corners[1][0]), float(corners[1][1]))
        self.end_gate.point_a = (float(corners[3][0]), float(corners[3][1]))
        self.end_gate.point_b = (float(corners[2][0]), float(corners[2][1]))

    def _channel_midpoints(self):
        """(start_mid, end_mid): the centre of each drawn gate, or None."""
        if not (self.start_gate and self.end_gate):
            return None
        sa, sb = np.array(self.start_gate.point_a, float), np.array(self.start_gate.point_b, float)
        ea, eb = np.array(self.end_gate.point_a, float), np.array(self.end_gate.point_b, float)
        return tuple((sa + sb) / 2.0), tuple((ea + eb) / 2.0)

    def _channel_corners(self, gray=None, detect=False):
        """The channel as a four-sided polygon, plus the rectified strip size.

        The operator's two gates ARE the polygon: the start gate is one end of
        the channel, the end gate the other, and the sides join their matching
        endpoints. That quad is mapped onto a rectangle to read the profile
        (see _rectify), so a channel that is slanted or narrows along its length
        is straightened, exactly as drawn. Nothing is detected per frame.

        `detect=True` is the explicit Fit: find the channel walls in `gray`, and
        when found, snap the gates to them (the polygon then follows the real
        walls). It falls back to the drawn gates when no walls are found.
        Returns None when the gates do not make a usable quad.
        """
        start, end = self.start_gate, self.end_gate
        if not start or not end: return None
        mids = self._channel_midpoints()
        if mids is None: return None
        start_mid, end_mid = (np.array(m, float) for m in mids)
        axis = end_mid - start_mid
        if np.linalg.norm(axis) < 4:
            self._report_bad_geometry((np.array(start.point_a, float), np.array(start.point_b, float),
                                       np.array(end.point_a, float), np.array(end.point_b, float)))
            return None

        if detect:
            walls = self._channel_walls(gray, start_mid, end_mid)
            if walls is not None:
                corners, width, length = self._corners_from_walls(walls, start_mid, end_mid)
                if corners is not None:
                    self._adopt_channel_corners(corners)
                    return corners, width, length
        sa, sb = np.array(start.point_a, float), np.array(start.point_b, float)
        ea, eb = np.array(end.point_a, float), np.array(end.point_b, float)
        geometry = self._corners_from_gates(sa, sb, ea, eb, axis)
        if geometry is None:
            self._report_bad_geometry((sa, sb, ea, eb))
        return geometry

    def _report_bad_geometry(self, pts) -> None:
        key = tuple(round(float(v), 1) for p in pts for v in p)
        if self._geometry_reported == key:
            return
        self._geometry_reported = key
        try:
            from .logging_bus import log_event
            log_event("TRACKERS",
                      f"{self.name}: the start and end gates do not form a usable channel "
                      f"(too short, or the lines cross); redraw them", level="WARN",
                      tracker=self.name)
        except Exception:
            pass

    def _max_channel_width(self):
        """Widest channel that is still credible for the gates as drawn.

        P7B fix. The drawn gates cross the channel, so their own length is the
        operator's estimate of how wide it is. A detection much wider than that
        is not a better measurement of the channel -- it is a different object
        entirely, and adopting it would inflate the ROI that the next
        recalibrate measures against. Returns None when there are no gates to
        measure, which leaves detection unbounded rather than wrongly refused.
        """
        gate = self.start_gate if (self.start_gate and self.end_gate) else None
        if gate is None:
            return None
        a = np.array(gate.point_a, float)
        b = np.array(gate.point_b, float)
        length = float(np.hypot(b[0] - a[0], b[1] - a[1]))
        if length < 4.0:
            return None
        return length * WALL_MAX_WIDTH_FACTOR

    def _channel_walls(self, gray, start_mid, end_mid):
        """Detect the channel walls once per gate geometry.

        Only the explicit Fit calls this (snap_gates); nothing runs it per
        frame. It is contour work over the full frame, so the result is still
        keyed on the gate geometry and polarity and recomputed only when a gate
        moves, and Fit clears it first (see _invalidate_walls) so every press
        looks at a fresh frame.
        """
        # Polarity is part of the key: an inverted tracker detects walls
        # differently (see _detect_walls), so toggling Inverted re-detects
        # once. Threshold, edge and save changes still leave the cache alone.
        key = (round(float(start_mid[0]), 2), round(float(start_mid[1]), 2),
               round(float(end_mid[0]), 2), round(float(end_mid[1]), 2),
               bool(self.inverted))
        if self._wall_cache_key == key:
            return self._wall_cache
        if gray is not None and getattr(gray, "size", 0):
            # Wall detection is contour work over the full frame and is by far
            # the most expensive thing an array tracker can do, so it gets its
            # own row. It runs twice a session, at calibration -- a row that
            # only appears occasionally is precisely the one worth seeing.
            t_w = time.perf_counter()
            max_w = self._max_channel_width()
            dbg = {"notes": [], "start": [float(v) for v in start_mid],
                   "end": [float(v) for v in end_mid], "max_width": max_w,
                   "inverted": bool(self.inverted),
                   "corridor": _corridor_quad(start_mid, end_mid),
                   "frame": [int(gray.shape[1]), int(gray.shape[0])]}
            detected = _detect_walls(gray, start_mid, end_mid, max_w,
                                     inverted=self.inverted,
                                     reach=None if max_w is None
                                     else max_w / WALL_MAX_WIDTH_FACTOR, dbg=dbg)
            self._wall_debug = dbg
            timings.record("Tracking", "wall_detect", (time.perf_counter() - t_w) * 1000.0)
            self._wall_detections += 1
            if detected is not None:
                first, second, flow = detected
                result = {"flow": flow, "first": first, "second": second}
                self._wall_cache_key, self._wall_cache = key, result
                return result
            # P7B: a MISS is now cached too, and this is the change that removes
            # the cost rather than shrinking it. Only a hit used to be cached, so
            # on a frame with no channel -- every frame, on a non-microscope
            # view -- the full-frame blur+threshold+contour repeated ~100x/second
            # forever. The original worry was that caching a miss latches the
            # tracker onto its drawn gates after one bad frame; with detection
            # running once at calibration rather than per frame, a latched miss
            # is corrected by pressing Recalibrate, which is the honest way to
            # say "look again". Re-armed ONLY by _invalidate_walls.
            self._wall_cache_key, self._wall_cache = key, None
            self._report_wall_miss(key)
            return None
        return None

    def wall_debug(self) -> dict:
        """The last wall detection's working, for the debug overlay.

        `detected` is False until Fit to walls has run: nothing detects on its
        own.
        """
        dbg = self._wall_debug
        if not dbg:
            return {"detected": False, "notes": ["No detection has run yet. The channel is "
                                                  "your two gates as drawn; press Fit to walls "
                                                  "to detect the walls and see how."]}
        out = dict(dbg)
        out["detected"] = True
        out["chosen"] = next((c["tag"] for c in dbg.get("candidates", []) if c["chosen"]), None)
        out["cached"] = self._wall_cache is not None
        return out

    def _report_wall_miss(self, key) -> None:
        """Say once, through the log the operator already has open.

        P7B. A permanent miss used to be invisible from the UI and would have
        logged every frame at ~100/second if it had been wired up naively. The
        guard keys on the geometry, so a re-aimed tracker that also misses is
        reported again -- once for that aim -- but a stationary one is not.
        """
        if self._wall_miss_reported == key:
            return
        self._wall_miss_reported = key
        try:
            from .logging_bus import log_event
            log_event("TRACKERS",
                      f"{self.name}: no channel walls found; the gates stay as drawn", level="WARN",
                      tracker=self.name)
        except Exception:
            # Never let reporting a measurement break the measurement.
            pass

    def _invalidate_walls(self):
        """Force the next evaluate() to re-detect. Backs the Recalibrate button.

        P7B: also clears the once-only miss report, so a re-aim that still misses
        says so again. The operator pressed the button; silence would be a lie.
        """
        self._wall_cache_key = None
        self._wall_cache = None
        self._wall_miss_reported = None

    def snap_gates(self, gray) -> bool:
        """Re-measure the channel and re-adopt it as the gates.

        Kept as the explicit Recalibrate action, but it is now just
        "detect again": _channel_corners adopts the corners as the gates on
        every frame (_adopt_channel_corners), so there is no separate snapping
        step left to get wrong. Returns False when the channel cannot be found,
        leaving the gates exactly as they were.

        The cache is dropped first so every press re-detects on a fresh frame.
        """
        if self.type == "gate": return self.fit_gate(gray)
        if self.type != "array" or gray is None or not getattr(gray, "size", 0):
            return False
        mids = self._channel_midpoints()
        if mids is None:
            self._invalidate_walls()
            return False
        start_mid, end_mid = (np.array(m, float) for m in mids)
        self._invalidate_walls()
        # _channel_corners FALLS BACK to the drawn gates when detection misses and
        # still returns a geometry, so its result cannot be used to answer "did
        # this work". _channel_walls cannot lie that way: it is None unless the
        # walls were actually found on THIS frame.
        #
        # P7B: the failure path deliberately does NOT invalidate again. It used
        # to, which meant every Recalibrate press on a frame with no channel
        # re-armed detection for the next frame and the next -- the exact
        # per-frame repetition this phase exists to remove. The caller
        # (/api/trackers/{name}/recalibrate) already invalidates after this
        # returns, so the operator can retry.
        if self._channel_walls(gray, start_mid, end_mid) is None:
            return False
        self._channel_corners(gray, detect=True)
        return True

    def fit_gate(self, gray) -> bool:
        """Snap a LINE gate across the detected channel walls.

        The array has always been able to do this; a line gate could not, because
        wall detection is handed a start->end centreline and a line gate has only
        one gate, not a pair. So the centreline here is synthesised from the gate
        itself: the gate is a cross-section of the channel, so the flow axis is
        its PERPENDICULAR through its own midpoint, and the walls are found by
        walking that.

        The gate is then rewritten to span wall to wall and square to the flow.
        That is the whole point of fitting rather than measuring: a hand-drawn
        gate is however long and at whatever angle it was clicked, which makes
        the sampled strip pinch along its length and biases the mean grey. A
        fitted gate has constant width for the whole run.

        OPT-IN, never automatic. A line gate is usually placed deliberately at a
        specific point -- the needle tip, say -- and silently re-fitting one on
        load would move it somewhere the operator did not ask for. This runs only
        when the button is pressed, and returns False (leaving the gate exactly
        as drawn) when no channel is found.
        """
        gate = self.gates[0] if self.gates else None
        if gate is None or gray is None or not getattr(gray, "size", 0):
            return False
        a = np.array(gate.point_a, float); b = np.array(gate.point_b, float)
        if np.linalg.norm(b - a) < 4: return False
        mid = (a + b) / 2
        # Scan ACROSS the gate. A line gate is a cross-section, so the flow
        # runs perpendicular to it; _channel_run walks this line and finds the
        # bright run, and _detect_walls turns that into the two side walls.
        # (Scanning along the gate instead finds no run at all: a line gate has
        # no second gate to walk to, so the walk leaves the channel.)
        axis = np.array([-(b - a)[1], (b - a)[0]], float)   # perpendicular
        if np.linalg.norm(axis) < 1e-6: return False
        axis = axis / np.linalg.norm(axis)
        # Walk far enough either way to clear the channel, bounded so a gate
        # drawn far from any channel cannot scan the whole frame.
        reach = max(200.0, float(np.linalg.norm(b - a)) * 4)
        start_mid = mid - axis * reach
        end_mid = mid + axis * reach
        walls = _detect_walls(gray, start_mid, end_mid, inverted=gate.inverted)
        if walls is None: return False
        # _detect_walls returns (first, second, flow) lines, not the dict the
        # cached _channel_walls path builds. Keep the two shapes straight here.
        walls = {"first": walls[0], "second": walls[1], "flow": walls[2]}
        flow = np.array(walls["flow"], float)
        # Intersect the detected wall lines with the perpendicular through the
        # gate's own midpoint. Both walls are long spans of the channel itself,
        # so this is well conditioned; the fitted gate is then square to the
        # flow axis rather than to however the operator happened to drag it.
        # A fitted gate is a channel cross-section, so it can only be as long as
        # the channel is wide. reach bounds the scan, so a corner much further
        # than that means the walls came back parallel to the flow and the
        # intersection has run away -- refuse rather than write it.
        corners = _wall_corners_at(walls, mid, flow, max_len=reach)
        if corners is None: return False
        # Use the wall-hit POINTS. The previous version measured the span here
        # and then rebuilt the endpoints as mid +/- flow*half -- i.e. it laid
        # the gate out ALONG the flow, so a horizontal channel got a horizontal
        # gate lying on top of it instead of one crossing it.
        # Plain floats: these are persisted to JSON, and numpy scalars are not
        # json-serialisable.
        gate.point_a = (float(corners[0][0]), float(corners[0][1]))
        gate.point_b = (float(corners[1][0]), float(corners[1][1]))
        self._invalidate_walls()
        return True

    def _corners_from_walls(self, walls, start_mid, end_mid):
        """Quad bounded by the detected walls, spanning gate-to-gate.

        The two wall lines are ~600px spans of the channel itself, so slicing
        them with a perpendicular through each gate midpoint is well conditioned
        and both gates recover the same width. (The previous version sliced two
        per-gate contour fragments instead, and got 66px at one gate and 42px at
        the other for the same 33px channel.)
        """
        (p1, d1), (p2, d2) = walls["first"], walls["second"]
        flow = np.array(walls["flow"], float)
        # Perpendicular to the flow axis , not to d1. The walls are the measured
        # thing; the perpendicular has to be taken with respect to it.
        perp = (-flow[1], flow[0])
        corners, widths = [], []
        for mid in (start_mid, end_mid):
            corner_a = _line_intersect(p1, d1, mid, perp)
            corner_b = _line_intersect(p2, d2, mid, perp)
            if corner_a is None or corner_b is None:
                return None, 0, 0
            corners.append((corner_a, corner_b))
            widths.append(float(np.hypot(corner_b[0] - corner_a[0],
                                         corner_b[1] - corner_a[1])))
        quad = np.float32([corners[0][0], corners[0][1], corners[1][1], corners[1][0]])
        return (quad,
                _span_to_rows(sum(widths) / 2),
                max(2, int(round(np.linalg.norm(np.array(end_mid, float)
                                               - np.array(start_mid, float))))))

    @staticmethod
    def _corners_from_gates(sa, sb, ea, eb, axis):
        """The drawn gates as a quad [start_a, start_b, end_b, end_a], or None.

        Each gate is oriented on its OWN against the flow axis, so it does not
        matter which way the operator dragged either line: start_a and end_a
        always sit on the same side of the channel. Orienting only the start
        gate (as this used to) left the end gate's endpoints swapped whenever
        it was drawn the other way, and the quad twisted into a bow-tie.

        None when the lines cannot bound a channel: a gate a couple of pixels
        long, or a quad that is not convex (the gates cross, or the sides
        fold back over each other), which no perspective map can straighten.
        """
        direction = axis / np.linalg.norm(axis)

        def oriented(p, q):
            cross = float((q - p)[0] * direction[1] - (q - p)[1] * direction[0])
            return (p, q) if cross >= 0 else (q, p)

        a, b = oriented(sa, sb)
        c, d = oriented(ea, eb)
        if min(np.linalg.norm(b - a), np.linalg.norm(d - c)) < 2.0:
            return None
        quad = [a, b, d, c]
        signs = []
        for i in range(4):
            p0, p1, p2 = quad[i], quad[(i + 1) % 4], quad[(i + 2) % 4]
            turn = float((p1 - p0)[0] * (p2 - p1)[1] - (p1 - p0)[1] * (p2 - p1)[0])
            signs.append(turn)
        if not (all(t > 1e-6 for t in signs) or all(t < -1e-6 for t in signs)):
            return None
        corners = np.float32(quad)
        width = _span_to_rows((np.linalg.norm(b - a) + np.linalg.norm(d - c)) / 2)
        length = max(2, int(round(np.linalg.norm(axis))))
        return corners, width, length

    def _rectify(self, gray, geometry=None):
        """Mean GREY per column along the rectified channel.
        P25: this is now the DETECTION signal, not just the display trace --
        it is what the plot draws AND what the edge pairs are cut from, so
        there is exactly one threshold in the system and it is the one the
        operator can see and move.

        Deliberately NOT cropped. With INTER_LINEAR the source sampling
        depends on the transform's absolute origin: building the transform
        from crop-shifted corners measurably changes which pixels are read
        (verified: every column moves by up to 77 grey). The full-frame warp
        costs 0.01 ms, so there is nothing to win by cropping.
        """
        if geometry is None: geometry = self._channel_corners(gray)
        if not geometry: return None
        corners, width, length = geometry
        transform = cv2.getPerspectiveTransform(corners, self._dest_rect(width, length))
        rectified = cv2.warpPerspective(gray, transform, (length, width), flags=cv2.INTER_LINEAR)
        return np.mean(rectified, axis=0).astype(np.float32)

    @staticmethod
    def _dest_rect(width, length):
        return np.float32([[0, 0], [0, width-1], [length-1, width-1], [length-1, 0]])

    def _droplet_contours(self, geometry):
        """Map each edge pair back to frame coordinates as a quad.

        Mirrors the notebook (cells 205-276): the droplet is a span in the
        rectified profile, so its outline is that span's two edges projected
        back through the same perspective transform used to read the profile.
        The span is now the (fall, rise) edge pair rather than a tracked
        interval -- the same two numbers, but they are edges of the droplet
        rather than the bounds of a sub-threshold run.

        It spans the FULL rectified height. This used to inset the box to 12
        rows, which drew a thin band floating inside the channel instead of a
        box that fits inside it -- visible as a green rectangle about half the
        channel's height. The notebook uses the whole width (tl/tr to bl/br),
        and so does this.
        """
        if not geometry or not (self._live_pairs or self._live_partials): return []
        corners, width, length = geometry
        try:
            inverse = cv2.getPerspectiveTransform(self._dest_rect(width, length), corners)
        except cv2.error:
            return []
        rows = max(1, width - 1)          # full height of the rectified strip
        out = []
        # Open spans (partial mode) run to the array's end; they are drawn so
        # the plug is visible, and flagged so the canvas can dash them.
        pairs = (self._live_pairs + self._live_partials)[:50]
        valid_pairs = []
        quads = []
        for pair in pairs:
            fall = 0.0 if pair["fall"] is None else pair["fall"]
            rise = length - 1 if pair["rise"] is None else pair["rise"]
            start = float(np.clip(fall, 0, length - 1))
            stop = float(np.clip(rise, 0, length - 1))
            if stop - start < 1: continue
            valid_pairs.append((pair, start, stop))
            quads.append([[start, 0.0], [start, float(rows)], [stop, float(rows)], [stop, 0.0]])
        if not quads:
            return []
        pts_arr = np.array(quads, dtype=np.float32).reshape(-1, 1, 2)
        trans = cv2.perspectiveTransform(pts_arr, inverse).reshape(-1, 4, 2)
        for (pair, start, stop), points in zip(valid_pairs, trans):
            out.append({"id": pair.get("id", 0),
                        "partial": bool(pair.get("partial")),
                        "frac": round((stop - start) / max(1, length), 4),
                        "points": [[round(float(x), 1), round(float(y), 1)] for x, y in points]})
        return out

    def _edge_markers(self, geometry):
        """The crossings themselves, in the 0..1 along-channel space.

        The plot draws a green dot where the trace meets the threshold, so the
        operator can see the exact pair the counter acted on instead of
        inferring it from a box. `frac` is along the channel; `y` is the
        threshold value, which is where the dot belongs on the trace.
        """
        if not geometry or not (self._live_pairs or self._live_partials): return []
        length = max(1, geometry[2])
        out = []
        for pair in self._live_pairs + self._live_partials:
            for kind in ("fall", "rise"):
                if pair[kind] is None:      # the edge outside the array
                    continue
                out.append({"id": pair.get("id", 0), "kind": kind,
                            "frac": round(float(pair[kind]) / length, 4),
                            "y": round(float(self.threshold), 1)})
        return out

    def _counts_detection(self, accepted):
        """One detection per droplet passage, not per transition.

        A line gate normally reports a rising then a falling edge for the same
        droplet, so counting both would double every passage. Prefer the rising
        edge; only fall back to falling when the configured action ignores it.

        A tracker with NO actions at all still counts on the rising edge. The old
        rule required an action to accept the edge first, which meant a tracker
        set up purely to *watch* the channel , draw it, see the crossings, watch
        the number go up , reported a permanent zero while its plot filled with
        markers. Counting is observation; only *firing a command* needs an action.
        """
        if not accepted:
            return False
        if not any(a.enabled for a in self.actions):
            return accepted == "rising"
        if self._action_accepts("rising"):
            return accepted == "rising"
        return self._action_accepts("falling") and accepted == "falling"

    def _wave_value(self, t):
        """The square wave at perf_counter time `t`: offset + amplitude for
        duty_pct of every period, offset - amplitude for the rest."""
        w = self.wave
        high = (t * 1000.0 / w["period_ms"]) % 1.0 < w["duty_pct"] / 100.0
        v = w["offset"] + (w["amplitude"] if high else -w["amplitude"])
        return max(0.0, v + (float(np.random.normal(0.0, w["noise"])) if w["noise"] else 0.0))

    def _evaluate_gate(self, gray, frame_idx, timestamp):
        gate = self.gates[0] if self.gates else None
        if self.wave is not None:
            intensity = self._wave_value(timestamp)
        else:
            intensity = gate.mean_intensity(gray) if gate else None
        if intensity is None:
            # The gate samples nothing this frame. Skipping keeps _prev_active as
            # it was, so the state machine resumes where it left off instead of
            # firing a falling edge into the dark and a rising edge back out of
            # it. Neither crossing corresponds to a droplet. The last result is
            # re-stated, or a zero-valued one before the first real sample, so
            # the caller always gets a TrackerResult back.
            return self._last_result or TrackerResult(
                self.name, timestamp, frame_idx, 0.0, None,
                self._prev_active, None, count=self._count)
        active = gate.is_active(intensity) if gate else False
        accepted = gate.detect_edge(active) if gate else None
        if accepted:
            self._last_edge, self._last_edge_at = accepted, time.time()
            # PHASE 1: a line tracker has ONE gate, so it must say so. Leaving
            # `_last_edge_gate` as None made `_gate_is_lit` treat the pulse as
            # "no gate named" and light EVERY gate of the tracker -- which, once
            # the clock bug below was also fixed, would latch green forever
            # instead of for one flash.
            self._last_edge_gate = gate.name
            if self._counts_detection(accepted):
                self._count += 1
        self._prev_active = active
        self._append_sample(intensity, accepted)
        self._last_result = TrackerResult(self.name, timestamp, frame_idx, intensity, None,
                                          active, accepted, profile=[intensity], count=self._count)
        return self._last_result

    def _action_edge(self, detected, source, current_intervals, length):
        """Fire at most one action per (droplet, edge).

        Rise/fall is implied by the start->end ordering plus `inverted`, so there
        is no source selector: the gate that reports an edge identifies the
        droplet, and the dedupe key stops both gates double-firing the script.
        """
        if not detected or not self._action_accepts(detected) or not current_intervals:
            return None, None
        # "start" picks the pair whose entry edge is nearest the channel entrance,
        # "end" the pair whose exit edge is nearest the exit. The keys are the
        # edge pair's fall/rise, which is what the detector emits now; the old
        # code read start/stop, the keys of a tracked interval.
        if source == "start": item = min(current_intervals, key=lambda v: abs(v["fall"]))
        else: item = min(current_intervals, key=lambda v: abs(v["rise"] - length))
        key = (item["id"], detected)
        if key in self._emitted: return None, None
        self._emitted.append(key)
        return detected, item["id"]

    def _evaluate_array(self, gray, frame_idx, timestamp):
        # P7B: geometry and profile both come from the one frame the operator is
        # looking at. This used to take a second, unfiltered `scene` image, so
        # the outline was measured on different pixels from the profile drawn
        # beside it.
        geometry = self._channel_corners(gray)
        if not geometry: return TrackerResult(self.name, timestamp, frame_idx, count=self._count)
        # P25: the detection signal is the MEAN GREY of the rectified strip --
        # the same trace the plot draws, against the same threshold the operator
        # can see and move. The array sits inside the channel, so the mean
        # tracks the liquid level directly and a droplet is simply the excursion
        # below (or, when inverted, above) the threshold.
        #
        # The liquid-FRACTION profile this used is gone. It existed to stop a
        # near-flat signal fragmenting the channel into hundreds of phantom
        # droplets, but it hid the very thing the operator needs to see: with
        # two different signals there was a threshold on screen that was not the
        # one doing the detecting.
        raw_profile = self._rectify(gray, geometry)
        if raw_profile is None or not raw_profile.size:
            return TrackerResult(self.name, timestamp, frame_idx, count=self._count)
        length = geometry[2]
        crossings = _crossings(raw_profile, self.threshold, self.inverted, length)
        pairs = _edge_pairs(raw_profile, self.threshold, self.inverted, length)
        if self._run_t0 is None:
            self._run_t0 = timestamp
        self._run_t_last = timestamp
        # Velocity comes from the edges themselves, followed over many frames
        # (see _EdgeTracks), so it needs no droplet pair: a plug longer than the
        # array shows one edge and still has a speed. It is separate from the
        # pair matching below, which only decides what to count.
        self._track_speed(crossings, timestamp, length)
        if self.allow_partial:
            self._live_partials = _open_spans(crossings, length)
        else:
            self._live_partials = []

        # Speed needs to know where the pair was LAST frame, so pairs are still
        # matched across frames. That is the only history kept: a `counted` flag
        # rides along so a droplet is counted once, on completion, and never
        # recounted while it sits in the channel.
        previous = self._prev_pairs
        current = []
        used = set()
        for pair in pairs:
            match = None
            for index, before in enumerate(previous):
                if index in used: continue
                overlap = min(pair["rise"], before["rise"]) - max(pair["fall"], before["fall"])
                if overlap > 0:
                    match = (index, before); break
                # A droplet moving faster than its own width per frame has no
                # overlap with where it was last frame, and would otherwise look
                # like a brand new droplet every frame (and be counted again).
                # Bridge a gap no wider than the droplet itself. The cap stops
                # two genuinely separate droplets from being merged: measured 80
                # px apart, they were counted as one without it.
                gap = max(pair["fall"], before["fall"]) - min(pair["rise"], before["rise"])
                advance = (pair["fall"] + pair["rise"]) / 2 - (before["fall"] + before["rise"]) / 2
                if gap <= min(max(1.0, pair["width"]), GAP_BRIDGE_LIMIT) and advance > 0:
                    match = (index, before); break
            if match is None:
                item = dict(pair, counted=False, timestamp=timestamp)
            else:
                index, before = match; used.add(index)
                item = dict(pair, counted=before.get("counted", False), timestamp=timestamp)
            # Count on COMPLETION. A pair only exists once both of its edges are
            # inside the channel, so this fires once per droplet and the width
            # here is exact -- no clipping, no averaging, and no need to detect
            # the droplet's ABSENCE later, which is what used to multiply one
            # droplet into thirty-one counts.
            #
            # A pair whose `counted` flag came from last frame is the SAME
            # droplet, however briefly it went missing in between -- contrast
            # flicker that costs a frame must not renumber a droplet that was
            # already counted. See _COAST_FRAMES.
            if not item["counted"]:
                item["counted"] = True
                self._run_widths.append(pair["width"])
                # In partial mode the start gate does the counting (see
                # _partial_gate_edge); a completed pair still gets an id, a box
                # and its exact width, but is not counted a second time.
                if not self.allow_partial:
                    self._count += 1
                    self._width = pair["width"]
                    if timestamp > self._run_t0:
                        self._run_arrivals += 1
                        self._run_arrival_ts.append(timestamp)
                item["id"] = self._next_droplet_id
                self._next_droplet_id += 1
            else:
                item["id"] = before.get("id", 0)
            current.append(item)
        # Pairs that vanished this frame are carried for a frame or two, carrying
        # nothing but their `counted` flag and id. This is NOT the old coasting
        # pool: nothing is measured from it, no count is derived from its
        # departure, and it is dropped as soon as the limit passes. It exists
        # only so a droplet that flickers out of the profile for a frame is
        # still recognised as the same droplet when it returns -- without it a
        # momentary loss of contrast renumbers and recounts a droplet that was
        # already counted (measured 4 counts for one flickering droplet).
        for index, before in enumerate(previous):
            if index in used: continue
            missed = before.get("missed", 0) + 1
            if missed <= _COAST_FRAMES:
                current.append(dict(before, missed=missed))
        # The coasted entries exist only to carry identity. They are NOT part of
        # the current detection: drawing them would put a droplet box on a
        # droplet that is not there, and the edge-action lookup would fire for
        # one. Both read the live pairs, kept separately for one line.
        self._live_pairs = [item for item in current if "missed" not in item]
        self._prev_pairs = current
        self._profile = raw_profile.astype(float).tolist()
        self._raw_profile = raw_profile.tolist() if raw_profile is not None else None
        self._quad = [[float(x), float(y)] for x, y in geometry[0]]
        self._contours = self._droplet_contours(geometry)
        self._edges = self._edge_markers(geometry)
        start_intensity = self.start_gate.mean_intensity(gray)
        end_intensity = self.end_gate.mean_intensity(gray)
        if start_intensity is None or end_intensity is None:
            # A gate off the frame this sample: hold the previous state rather
            # than reading it as a black crossing. See mean_intensity().
            return self._last_result
        start_active = self.start_gate.is_active(start_intensity)
        end_active = self.end_gate.is_active(end_intensity)
        start_edge, end_edge = self.start_gate.detect_edge(start_active), self.end_gate.detect_edge(end_active)
        if self.allow_partial and start_edge:
            self._partial_gate_edge(start_edge, timestamp)
        edge, droplet_id = self._action_edge(start_edge, "start", self._live_pairs, length)
        gate_tag = "start" if edge else None
        if not edge:
            edge, droplet_id = self._action_edge(end_edge, "end", self._live_pairs, length)
            if edge: gate_tag = "end"
        if edge:
            self._last_edge, self._last_edge_at = edge, time.time()
            self._last_edge_gate = gate_tag
        self._prev_active = start_active or end_active
        self._append_sample(start_intensity, edge)
        self._last_result = TrackerResult(self.name, timestamp, frame_idx, start_intensity, end_intensity,
                                          self._prev_active, edge, droplet_id, self._profile,
                                          self._count, self._speed, self._width)
        return self._last_result

    def evaluate(self, frame_bgr, frame_idx=0, timestamp=0.0, px_um=1.0):
        """`frame_bgr` may be BGR or already grey.

        TrackerEngine.process() converts once per frame and hands the grey down,
        so the common path does no conversion at all. A BGR frame is still
        accepted because this is a public entry point used directly by the
        checks, and silently measuring a colour image as if it were grey would
        be a wrong answer rather than a slow one.
        """
        gray = frame_bgr if frame_bgr.ndim == 2 else cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
        if self.type == "array":
            # P7B: no separate `scene` frame. `_scene_frame` used to fetch the
            # pre-filter image here, justified by a comment saying the outline
            # moved when the operator toggled log transform or a histogram
            # mask. That was fixed long ago and the comment outlived it, so
            # every array tracker paid a global lookup plus a cvtColor to be
            # handed an image it then measured against a different one than the
            # operator is looking at.
            return self._evaluate_array(gray, frame_idx, timestamp)
        return self._evaluate_gate(gray, frame_idx, timestamp)

    def _track_speed(self, crossings, timestamp, length):
        """Feed this frame's crossings to the edge tracks and update the speed.

        `_speed` is the median over the live tracks, so one mismatched edge
        cannot skew it, and it holds its last value while nothing is moving.
        """
        live = self._edge_tracks.update(crossings, timestamp, length)
        if live:
            self._speed = float(np.median(live))
            self._inst_speeds.append((timestamp, self._speed))

    def _partial_gate_edge(self, edge, timestamp):
        """Pair edges at the start gate: falling (leading) then rising (trailing).

        The edge immediately after a falling edge must be its counterpart. A
        second falling edge means the first had no trailing edge -- noise, or
        a droplet too fast to see both -- so the first is discarded and the new
        one is held instead. A rising edge with nothing held is discarded too:
        that is a droplet already over the gate when tracking started.
        """
        if edge == "falling":
            if self._pend_fall is not None:
                self._partial_discards += 1
            self._pend_fall = timestamp
            return
        if edge != "rising":
            return
        if self._pend_fall is None:
            self._partial_discards += 1
            return
        t_fall = self._pend_fall
        self._pend_fall = None
        duration = timestamp - t_fall
        self._count += 1
        self._run_arrivals += 1
        self._run_arrival_ts.append(timestamp)
        # Speed while THIS plug crossed the gate, else the latest one.
        during = [v for t, v in self._inst_speeds if t_fall <= t <= timestamp]
        speed = float(np.mean(during)) if during else self._speed
        if speed > 0 and duration > 0:
            self._width = speed * duration
            self._run_est_sizes.append(self._width)

    def channel_width_px(self) -> float | None:
        """The channel's width in frame px: the mean length of the start and end
        gates. The gates are re-cut to the detected walls, so this is the
        measured channel, or the drawn gates' length where no walls were found.
        None for anything but an array."""
        if self.type != "array" or not (self.start_gate and self.end_gate):
            return None
        lengths = [float(np.hypot(g.point_b[0] - g.point_a[0], g.point_b[1] - g.point_a[1]))
                   for g in (self.start_gate, self.end_gate)]
        return float(np.mean(lengths))

    def run_stats(self, duration_s: float | None = None) -> dict:
        """Summary of everything counted since the last reset_state().

        `droplet_count` is every droplet measured, including those already in
        the channel when the window opened. Sizes are the per-droplet widths at
        completion and the velocity is the mean of the per-edge fitted speeds
        (see _EdgeTracks), both in rectified profile pixels (the tracker has no
        px->um calibration).

        `frequency_hz` is ARRIVALS per second: droplets that entered after the
        first frame, over the span of frames the tracker actually evaluated.
        The droplets the channel already held are excluded, or a 400 px channel
        holding four droplets would add four to every window and overstate a
        short window's rate badly. `duration_s` is the fallback span when the
        tracker evaluated fewer than two frames.
        """
        widths, avg_speed = list(self._run_widths), self._edge_tracks.mean()
        estimated = list(self._run_est_sizes)
        count = int(self._count)
        span = (self._run_t_last - self._run_t0
                if self._run_t0 is not None and self._run_t_last is not None else 0.0)
        if span <= 0:
            span = duration_s or 0.0
        # Frequency from the arrivals' own spacing when there are enough of
        # them: (n - 1) intervals over the time from first to last. Arrivals /
        # window is biased by where the window happens to cut the train --
        # measured 0.50 Hz for a true 0.64 Hz with 900 px plugs in a 4 s
        # window -- and long plugs make that worst, because few fit.
        ts = list(self._run_arrival_ts)
        if len(ts) >= 3 and ts[-1] > ts[0]:
            freq, freq_method = (len(ts) - 1) / (ts[-1] - ts[0]), "inter-arrival"
        elif span > 0:
            freq, freq_method = self._run_arrivals / span, "arrivals / window"
        else:
            freq, freq_method = None, None
        if self.allow_partial:
            # Partial mode: every detection's size is speed x gate time, so
            # long plugs and short droplets are measured the same way. Exact
            # pair widths, where a droplet fitted, are reported beside it.
            sizes, source = estimated, "speed x gate time"
        else:
            sizes, source = widths, "pair width"
        avg_size = float(np.mean(sizes)) if sizes else None
        avg_pair = float(np.mean(widths)) if widths else None
        scale = _positive(self.um_per_px)
        width_px = self.channel_width_px()
        to_um = (lambda v: None if v is None or scale is None else round(v * scale, 3))
        flow = flow_rate(avg_speed, width_px, scale, self.depth_um)
        volume = droplet_volume_nl(avg_size, width_px, scale, self.depth_um)
        return {"droplet_count": count,
                "arrivals": int(self._run_arrivals),
                "avg_size_px": None if avg_size is None else round(avg_size, 3),
                "avg_size_um": to_um(avg_size),
                "size_source": source,
                "avg_pair_size_px": None if avg_pair is None else round(avg_pair, 3),
                "avg_pair_size_um": to_um(avg_pair),
                "partial_discards": int(self._partial_discards) if self.allow_partial else None,
                "avg_velocity_px_s": None if avg_speed is None else round(avg_speed, 3),
                "avg_velocity_um_s": to_um(avg_speed),
                "frequency_hz": None if freq is None else round(freq, 4),
                "frequency_method": freq_method,
                # Flow = mean droplet velocity x elliptical channel cross-section.
                "um_per_px": scale,
                "channel_width_px": None if width_px is None else round(width_px, 3),
                "channel_width_um": to_um(width_px),
                "depth_um": self.depth_um,
                "flow_rate_um3_s": None if flow is None else round(flow["flow_rate_um3_s"], 3),
                "flow_rate_nl_min": None if flow is None else round(flow["flow_rate_nl_min"], 4),
                "avg_volume_nl": None if volume is None else round(volume, 6)}

    def _append_sample(self, intensity, edge):
        """Append one observation and advance the monotonic sample counter.

        `_sample_total` is what makes delta telemetry possible: it counts every
        sample ever produced, so a client can be told "you have missed N"
        instead of the server re-sending the whole retained window every tick.
        """
        self._intensity_history.append(intensity)
        self._edge_history.append(edge)
        self._sample_total += 1

    def telemetry(self, cursor=None):
        """Build one telemetry frame.

        With `cursor` (the number of samples the client already holds) this
        sends only the samples produced since then. Re-sending the full retained
        window at the UI rate was measured at 0.42 ms of json.dumps per client
        per tick -- 12.7% of a core at 10 sessions, ~32% at 24 -- all of it on
        the event loop holding the GIL, which starved the video producer thread.
        A seed (full retained window) is sent on connect and after a reset.
        """
        history, edges = self._intensity_history, self._edge_history
        total = self._sample_total
        seed = cursor is None
        if not seed:
            missing = total - cursor
            if missing < 0 or missing > len(history):
                # Client is ahead of us (server restarted) or fell so far behind
                # that the retained window no longer covers the gap.
                seed = True
            elif missing:
                history = list(history)[len(history) - missing:]
                edges = list(edges)[len(edges) - missing:]
            else:
                history, edges = [], []
        data = {"name": self.name, "type": self.type, "enabled": self.enabled,
                "active": bool(self._prev_active), "total": total, "seed": seed,
                "h": [round(v, 2) for v in history], "e": list(edges),
                "count": self._count, "speed_px_s": round(self._speed, 3),
                "width_px": round(self._width, 3), "last_edge": self._last_edge,
                "last_edge_gate": self._last_edge_gate,
                "last_edge_at": self._last_edge_at,
                "droplet_id": getattr(self._last_result, "droplet_id", None)}
        if self.type == "array":
            # The spatial profile is a per-frame snapshot, not a stream of
            # samples, so it cannot be delta-encoded. 1 decimal is ample for
            # plotting and keeps the payload small.
            data["profile"] = [round(v, 1) for v in self._profile]
            # Mean GREY per column, 0..255. Detection is literally
            # `gray > threshold`, so this is the signal the threshold actually
            # cuts, and it is the only array signal on a 0..255 scale. The UI
            # plots this one; the 0..1 liquid fraction above is a derived,
            # post-binarisation quantity and cannot be plotted against a
            # 0..255 threshold at all (which is why the drag did nothing).
            data["raw_profile"] = ([round(v, 1) for v in self._raw_profile]
                                   if self._raw_profile else None)
            # Outline overlay, also per-frame: the channel quad plus one contour
            # per tracked droplet, in frame pixels.
            data["quad"] = self._quad
            data["contours"] = self._contours
            data["droplet_edges"] = self._edges
            # How many times the channel has actually been re-detected. Exposed
            # so a check can assert the expensive part is NOT running per frame
            # and NOT re-running on a settings save , both of which happened.
            data["wall_detections"] = self._wall_detections
            data["allow_partial"] = self.allow_partial
            data["partial_discards"] = self._partial_discards
            # The readout is in um when the objective is calibrated. The
            # per-frame values above stay in px; these are what converts them.
            data["um_per_px"] = _positive(self.um_per_px)
            data["depth_um"] = self.depth_um
            width_px = self.channel_width_px()
            data["channel_width_px"] = None if width_px is None else round(width_px, 2)
            avg = self._edge_tracks.mean()
            data["avg_speed_px_s"] = None if avg is None else round(avg, 3)
            flow = flow_rate(avg, width_px, self.um_per_px, self.depth_um)
            data["flow_rate_nl_min"] = None if flow is None else round(flow["flow_rate_nl_min"], 4)
            volume = droplet_volume_nl(self._width, width_px, self.um_per_px, self.depth_um)
            data["volume_nl"] = None if volume is None else round(volume, 6)
        return data

    def live_state(self) -> dict:
        """The few numbers a program polling this tracker needs, without the
        history/profile payload `telemetry()` builds: whether the gate is
        active (which already honours `inverted`), the droplet count, and the
        last counted droplet's width and volume."""
        width_px = self._width if self.type == "array" else None
        volume = None
        if self.type == "array":
            volume = droplet_volume_nl(self._width, self.channel_width_px(),
                                       self.um_per_px, self.depth_um)
        return {"active": bool(self._prev_active), "count": self._count,
                "width_px": None if width_px is None else float(width_px),
                "volume_nl": None if volume is None else float(volume),
                "um_per_px": _positive(self.um_per_px), "enabled": self.enabled}

    def as_dict(self):
        data = {"name": self.name, "type": self.type, "enabled": self.enabled,
                "actions": [{"target": a.target, "command": a.command, "params": a.params,
                             "edge": a.edge, "enabled": a.enabled} for a in self.actions],
                "color": list(self.color), "active": bool(self._prev_active)}
        if self.type == "array":
            data.update({"start_gate": self.start_gate.as_dict(), "end_gate": self.end_gate.as_dict(),
                         "threshold": self.threshold, "inverted": self.inverted,
                         "length_tolerance": self.length_tolerance,
                         "allow_partial": self.allow_partial,
                         "depth_um": self.depth_um})
        else: data["gates"] = [gate.as_dict() for gate in self.gates]
        if self.wave is not None: data["wave"] = dict(self.wave)
        return data

    @classmethod
    def from_dict(cls, data):
        kind = data.get("type", "gate")
        if kind == "array":
            tracker = cls(name=data.get("name", "Array"), type="array",
                       actions=[TrackerAction(**a) for a in data.get("actions", [])],
                       color=tuple(data.get("color", (255, 40, 40))), enabled=data.get("enabled", True),
                       start_gate=LineGate.from_dict(data.get("start_gate", {})),
                       end_gate=LineGate.from_dict(data.get("end_gate", {})),
                       threshold=float(data.get("threshold", 128)),
                       inverted=bool(data.get("inverted", False)),
                       length_tolerance=float(data.get("length_tolerance", 0.03)),
                       allow_partial=bool(data.get("allow_partial", False)),
                       depth_um=data.get("depth_um"))
            return tracker
        square = kind == "square"
        return cls(name=data.get("name", "Tracker"), type="square" if square else "gate",
                   wave=clean_wave(data.get("wave")) if square else None,
                   gates=[LineGate.from_dict(g) for g in data.get("gates") or ([{}] if square else [])],
                   actions=[TrackerAction(**a) for a in data.get("actions", [])],
                   color=tuple(data.get("color", (255, 40, 40))), enabled=data.get("enabled", True))

    def reset_state(self):
        self._prev_pairs.clear(); self._live_pairs.clear()
        self._edges.clear()
        self._intensity_history.clear(); self._edge_history.clear()
        self._profile.clear(); self._quad.clear(); self._contours.clear()
        self._emitted.clear(); self._prev_active = False
        # Reset clears the run: droplet count plus the size/speed averages that
        # are accumulated until the next reset.
        self._count = 0
        self._speed = self._width = 0.0
        self._run_widths.clear()
        self._edge_tracks.reset(); self._inst_speeds.clear()
        self._run_t0 = self._run_t_last = None
        self._run_arrivals = 0
        self._pend_fall = None; self._partial_discards = 0
        self._run_est_sizes.clear()
        self._run_arrival_ts.clear()
        self._live_partials = []
        # Rewind the sample counter too: connected clients hold a cursor that now
        # exceeds our total, which makes telemetry() emit a fresh seed so their
        # plot clears instead of keeping the pre-reset window.
        self._sample_total = 0
        # Clear the last-edge marker so the UI stops reporting a pre-reset
        # detection and the gate colour returns to its default immediately.
        self._last_edge = None
        self._last_edge_at = 0.0
        self._last_edge_gate = None
        for gate in self.gates + ([self.start_gate, self.end_gate] if self.type == "array" else []):
            if gate: gate.reset_state()


class TrackerEngine:
    def __init__(self):
        self.trackers = {}; self._lock = threading.RLock()
        self.um_per_px: float | None = None
    def set_um_per_px(self, value):
        """The objective's um/px, shared by every tracker (and by any added or
        loaded later). It is a system setting, not part of a tracker's saved
        state."""
        with self._lock:
            self.um_per_px = _positive(value)
            for t in self.trackers.values():
                t.um_per_px = self.um_per_px
    def add_tracker(self, tracker): tracker.um_per_px = self.um_per_px; self.trackers[tracker.name] = tracker; return True
    def remove_tracker(self, name): return self.trackers.pop(name, None) is not None
    def get_tracker(self, name): return self.trackers.get(name)
    def has_active(self): return any(t.enabled for t in self.trackers.values())
    def clear_all(self): self.trackers.clear()
    def process(self, frame_bgr, px_um=1.0, timestamp=None, frame_idx=0):
        """Run every enabled tracker on one frame.

        `timestamp` is when the frame was captured (perf_counter seconds); the
        trackers' speeds are distances over the time between frames, so the
        time the frame happened to reach this thread is only the fallback.
        """
        results = []; now = time.perf_counter() if timestamp is None else timestamp
        # Convert the frame to grey ONCE per frame, here, rather than inside
        # each tracker's evaluate(). With two trackers that was two identical
        # full-frame cvtColor calls, and profiling put 0.268 s of 0.381 s in
        # cvtColor , it was the single largest cost in the whole engine, larger
        # than any measurement. Every tracker reads the same pixels, so the
        # conversion is pure duplicated work.
        t_gray = time.perf_counter()
        gray = frame_bgr if getattr(frame_bgr, "ndim", 0) == 2 else cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
        timings.record("Tracking", "to_gray", (time.perf_counter() - t_gray) * 1000.0)
        with self._lock:
            for tracker in self.trackers.values():
                if tracker.enabled:
                    # Per-tracker rows, so a slow tracker is named rather than
                    # hidden inside one engine-wide number.
                    t_t = time.perf_counter()
                    try: results.append(tracker.evaluate(gray, frame_idx=frame_idx, timestamp=now, px_um=px_um))
                    except Exception as exc: print(f"[TRACKERS] {tracker.name} error: {exc}", flush=True)
                    timings.record("Tracking", tracker.name, (time.perf_counter() - t_t) * 1000.0)
        return results
    def intensity_history(self, name, max_len=200):
        tracker = self.trackers.get(name)
        return (list(tracker._intensity_history)[-max_len:], list(tracker._edge_history)[-max_len:]) if tracker else ([], [])
    def telemetry(self, cursors=None):
        """Per-connection telemetry.

        `cursors` maps tracker name -> samples that client already holds, so
        each connection gets only what it has not seen. Connections without a
        cursor (first frame) get a seed.
        """
        with self._lock:
            return [t.telemetry(None if cursors is None else cursors.get(t.name))
                    for t in self.trackers.values()]
    def as_dict(self):
        with self._lock: return [t.as_dict() for t in self.trackers.values()]
    def load_dict(self, data):
        with self._lock:
            previous = self.trackers
            loaded = (ChannelTracker.from_dict(value) for value in data)
            fresh = {tracker.name: tracker for tracker in loaded}
            for tracker in fresh.values():
                tracker.um_per_px = self.um_per_px
            for name, tracker in fresh.items():
                # Carry the wall cache across a reload. Every settings save goes
                # through PUT /api/trackers -> here, and rebuilding the tracker
                # used to discard the cache, so the channel was re-detected from
                # one arbitrary frame on every threshold/edge/save , the
                # overlay jumped around each time. The cache is keyed on the gate
                # geometry, so a save that does not move a gate is free; a save
                # that DOES move one re-detects on its own.
                old = previous.get(name)
                if old is not None and old.type == tracker.type:
                    # The detection counter is a lifetime statistic of this
                    # tracker and always carries. It is deliberately OUTSIDE
                    # the cache branch below: if it were carried only when the
                    # cache is, then losing the cache would also reset the
                    # counter, and a redundant re-detection would look like no
                    # re-detection to anything measuring it.
                    tracker._wall_detections = old._wall_detections
                    # Carry the wall cache across a reload. Every settings save
                    # goes through PUT /api/trackers -> here, and rebuilding the
                    # tracker used to discard the cache, so the channel was
                    # re-detected from one arbitrary frame on every
                    # threshold/edge/save , the overlay jumped around each time.
                    # The cache is keyed on the gate geometry, so a save that
                    # does not move a gate is free; a save that DOES move one
                    # re-detects on its own.
                    tracker._wall_cache = old._wall_cache
                    tracker._wall_cache_key = old._wall_cache_key
            self.trackers = fresh

    def recalibrate(self, name: str | None = None, snap: bool = False,
                    gray=None) -> list[str]:
        """Drop the cached wall geometry; with `snap`, fit the gates to the walls.

        The fit is never automatic: the gates are the operator's drawing, and
        only this (the Fit button) moves them.
        """
        with self._lock:
            targets = ([self.trackers[name]] if name in self.trackers
                       else list(self.trackers.values()))
            for tracker in targets:
                if snap:
                    tracker.snap_gates(gray)
                tracker._invalidate_walls()
            return [t.name for t in targets]
