"""Spontaneous Characterization (internal id: lhs_spontaneous).

Maps the stable-dripping corridor of a pressure-driven T-junction (water main
channel, oil injected at the junction) on the P_w x P_o plane:

1. The operator measures the corridor by hand: 4 water pressures, each with the
   lowest and highest oil pressure that still drips. That is 8 vertices. The
   operator only judges each one yes/no ("a good vertex"); nothing is measured.
2. `generate()` fills the polygon they bound with N sample points.
3. `LhsRunner` visits every point: set both pumps, settle, reset the tracker,
   record, and write a results.json beside the standard session files. The 8
   vertices come FIRST, so they are characterized like every other point.

Everything a run needs is persisted in the chosen folder (config.json plus
lhs_points.csv), and each point is marked done as it completes, so a run that
is stopped, or a server that is restarted, picks up where it left off.

Pure logic and file I/O live here. The hardware, tracker engine and recorder
are injected as `RunnerHooks` by app/main.py, so this module never imports them.
"""
from __future__ import annotations

import asyncio
import csv
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

import numpy as np

from ..atomic import atomic_write, atomic_write_text

PROGRAM = "lhs_spontaneous"
SCHEMA = 1
CONFIG_NAME = "config.json"
POINTS_CSV = "lhs_points.csv"
RESULTS_NAME = "results.json"
N_ROWS = 4
KIND_VERTEX, KIND_SAMPLE = "vertex", "sample"
# Two coordinates (rounded to 0.01 mBar) this close are the same setpoint.
SAME_POINT_MBAR = 0.011
MAX_POINTS = 20_000
METHOD = ("area-uniform LHS: P_w = A^-1(u * A_total) over the corridor's "
          "cumulative area, P_o = L(P_w) + v * (U(P_w) - L(P_w)); u, v "
          "stratified into N strata each")

CSV_FIELDS = ["i", "kind", "P_w", "P_o", "done", "folder", "completed_at", "duration_s",
              "droplet_count", "arrivals", "avg_size_px", "avg_velocity_px_s", "frequency_hz",
              "P_w_read", "P_o_read", "size_source", "avg_pair_size_px", "partial_discards",
              "frequency_method", "avg_size_um", "avg_velocity_um_s", "avg_pair_size_um",
              "um_per_px", "magnification", "channel_width_px", "channel_width_um", "depth_um",
              "flow_rate_um3_s", "flow_rate_nl_min", "avg_volume_nl"]


class LhsError(ValueError):
    """A bad request: invalid vertices, an incompatible folder, and so on."""


# ── Geometry and sampling ────────────────────────────────────────────────

def validate_rows(rows) -> list[dict]:
    """The corridor rows, checked and sorted by P_w.

    Each row is one water pressure and the oil pressure range that still drips
    at it. The corridor is the region between the lower and the upper boundary,
    so every row must have low < high, and the P_w values must be distinct or
    the boundary is not a function of P_w.
    """
    if not isinstance(rows, list) or len(rows) != N_ROWS:
        raise LhsError(f"need exactly {N_ROWS} rows of (P_w, P_o low, P_o high)")
    out = []
    for k, row in enumerate(rows, 1):
        try:
            pw, lo, hi = (float(row[key]) for key in ("P_w", "P_o_low", "P_o_high"))
        except (KeyError, TypeError, ValueError):
            raise LhsError(f"row {k}: P_w, P_o_low and P_o_high must all be numbers")
        if not all(np.isfinite(v) for v in (pw, lo, hi)):
            raise LhsError(f"row {k}: values must be finite")
        if not lo < hi:
            raise LhsError(f"row {k}: P_o low ({lo:g}) must be below P_o high ({hi:g})")
        out.append({"P_w": pw, "P_o_low": lo, "P_o_high": hi})
    out.sort(key=lambda r: r["P_w"])
    pws = [r["P_w"] for r in out]
    if len(set(pws)) != len(pws):
        raise LhsError("the P_w values must all be different")
    return out


def polygon(rows) -> list[list[float]]:
    """The 8 vertices in drawing order: lower boundary left to right, then the
    upper boundary right to left, so the outline never crosses itself."""
    rows = validate_rows(rows)
    lower = [[r["P_w"], r["P_o_low"]] for r in rows]
    upper = [[r["P_w"], r["P_o_high"]] for r in reversed(rows)]
    return lower + upper


def vertex_points(rows) -> list[list[float]]:
    """The 8 corridor vertices as setpoints, in the order they are recorded:
    for each water pressure (ascending), the low oil pressure then the high."""
    out = []
    for r in validate_rows(rows):
        out.append([round(r["P_w"], 2), round(r["P_o_low"], 2)])
        out.append([round(r["P_w"], 2), round(r["P_o_high"], 2)])
    return out


def with_vertices(sample, rows) -> tuple[list[list[float]], int]:
    """The run list: the 8 vertices first, then the sample.

    A sample point that IS a vertex (the boundary design places one on every
    vertex) is dropped from the sample, so no setpoint is recorded twice. The
    sample's own order is kept (it is random on purpose). Returns
    (points, number_of_vertices_at_the_front).
    """
    verts = vertex_points(rows)
    rest = [[float(p[0]), float(p[1])] for p in sample
            if not any(abs(p[0] - v[0]) < SAME_POINT_MBAR and abs(p[1] - v[1]) < SAME_POINT_MBAR
                       for v in verts)]
    return verts + rest, len(verts)


def point_in_polygon(pt, poly) -> bool:
    """Even-odd ray cast, inclusive of the boundary within a tiny tolerance."""
    x, y = float(pt[0]), float(pt[1])
    inside = False
    n = len(poly)
    for k in range(n):
        (x0, y0), (x1, y1) = poly[k], poly[(k + 1) % n]
        # On-edge counts as inside: the corridor boundary is a valid regime.
        cross = (x1 - x0) * (y - y0) - (y1 - y0) * (x - x0)
        if abs(cross) < 1e-9 and min(x0, x1) - 1e-9 <= x <= max(x0, x1) + 1e-9 \
                and min(y0, y1) - 1e-9 <= y <= max(y0, y1) + 1e-9:
            return True
        if (y0 > y) != (y1 > y):
            xi = x0 + (y - y0) * (x1 - x0) / (y1 - y0)
            if x < xi:
                inside = not inside
    return inside


DESIGNS = ("cvt", "lhs")
CVT_MAX_POINTS = 5000
CVT_METHOD = ("space-filling CVT: Lloyd / k-means centroids of a dense uniform "
              "sample of the corridor, initialised from an area-uniform LHS")
CVT_BOUNDARY_METHOD = ("space-filling CVT with the boundary: points spaced along the "
                       "corridor outline (every vertex included) are fixed generators, "
                       "and Lloyd's iteration places the rest around them")


def _corridor(rows):
    """The area mapping shared by every design: (u, v) in the unit square to a
    point in the corridor, with u following cumulative AREA so a uniform (u, v)
    is uniform over the corridor."""
    pw = np.array([r["P_w"] for r in rows])
    lo = np.array([r["P_o_low"] for r in rows])
    hi = np.array([r["P_o_high"] for r in rows])
    grid = np.linspace(pw[0], pw[-1], 8193)
    width = np.interp(grid, pw, hi) - np.interp(grid, pw, lo)
    # Cumulative trapezoid of the width: the corridor area left of each P_w.
    area = np.concatenate(([0.0], np.cumsum((width[1:] + width[:-1]) / 2 * np.diff(grid))))
    area /= area[-1]

    def to_corridor(u, v):
        p_w = np.interp(u, area, grid)
        low_at, high_at = np.interp(p_w, pw, lo), np.interp(p_w, pw, hi)
        return np.column_stack([p_w, low_at + v * (high_at - low_at)])
    return to_corridor


def _lhs_unit(rng, n):
    u = (rng.permutation(n) + rng.random(n)) / n
    v = (rng.permutation(n) + rng.random(n)) / n
    return u, v


def _cvt(to_corridor, rng, n, seed, poly):
    """Centroidal Voronoi tessellation of the corridor: n points, each the
    centroid of the region nearest it. Near-hexagonal spacing, no clumps and
    no holes, which is what a 2-D response surface wants.

    Lloyd's iteration is k-means on a dense uniform sample; OpenCV's C++
    k-means does it in ~3 s for n = 1000 (pure numpy took 108 s). Initialised
    from an area-uniform LHS so it starts spread out and converges fast.
    """
    import cv2
    m = max(40_000, 40 * n)
    sample = to_corridor(rng.random(m), rng.random(m)).astype(np.float32)
    init = to_corridor(*_lhs_unit(rng, n)).astype(np.float32)
    labels = np.empty((m, 1), np.int32)
    for s0 in range(0, m, 8192):
        d = ((sample[s0:s0 + 8192, None, :] - init[None, :, :]) ** 2).sum(axis=2)
        labels[s0:s0 + 8192, 0] = d.argmin(axis=1)
    cv2.setRNGSeed(int(seed) % (2 ** 31))
    crit = (cv2.TERM_CRITERIA_MAX_ITER + cv2.TERM_CRITERIA_EPS, 40, 1e-3)
    _, labels, centres = cv2.kmeans(sample, n, labels, crit, 1, cv2.KMEANS_USE_INITIAL_LABELS)
    centres = centres.astype(np.float64)
    # A centroid of a cell on a concave stretch of boundary can fall just
    # outside the corridor; snap it to the nearest sample in its own cell.
    labels = labels.ravel()
    for k in range(n):
        if not point_in_polygon(centres[k], poly):
            members = sample[labels == k]
            if len(members):
                d = ((members - centres[k]) ** 2).sum(axis=1)
                centres[k] = members[int(d.argmin())]
    # k-means returns centres in label order; shuffle so the run order stays
    # random (drift and hysteresis decorrelated from pressure).
    return centres[rng.permutation(n)]


def _boundary_points(poly, n):
    """Points along the corridor outline at the spacing an n-point CVT has.

    A boundary generator owns about half a cell, so with hexagonal cells of
    area (sqrt(3)/2) h^2 the corridor area A = (sqrt(3)/2) h^2 (n - P/(2h)) for
    perimeter P; that quadratic gives the spacing h. Every vertex is kept, so
    the measured corners are always sampled, and each edge is split evenly.
    Returns (points, h), or (None, h) when the outline alone would use up n.
    """
    poly = np.asarray(poly, dtype=np.float64)
    nxt = np.roll(poly, -1, axis=0)
    lengths = np.hypot(*(nxt - poly).T)
    x, y = poly[:, 0], poly[:, 1]
    area = abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))) / 2
    perim = float(lengths.sum())
    r3 = np.sqrt(3.0)
    h = ((r3 / 4) * perim + np.sqrt((3 / 16) * perim ** 2 + 2 * r3 * n * area)) / (r3 * n)
    pts = []
    for a, b, length in zip(poly, nxt, lengths):
        if length < 1e-9:
            continue
        k = max(1, int(round(length / h)))
        pts.extend(a + (b - a) * (j / k) for j in range(k))
    if len(pts) >= n:
        return None, h
    return np.array(pts), h


def _nearest(sample, gens, sample_sq):
    """Index of the nearest generator for every sample (exact, chunked)."""
    g = gens.astype(np.float32)
    g_sq = (g ** 2).sum(axis=1)
    out = np.empty(len(sample), np.int64)
    step = max(1024, 16_000_000 // max(1, len(g)))
    for s0 in range(0, len(sample), step):
        blk = sample[s0:s0 + step]
        d = sample_sq[s0:s0 + step, None] - 2.0 * (blk @ g.T) + g_sq[None, :]
        out[s0:s0 + step] = d.argmin(axis=1)
    return out


def _cvt_boundary(to_corridor, rng, n, seed, poly, iters: int = 12):
    """A CVT that includes the corridor's outline.

    A plain CVT keeps every point about half a spacing inside the boundary, so
    the measured edges of the dripping regime -- often where the response
    changes fastest -- are never sampled. Here points are spaced along the
    outline first and held FIXED as Voronoi generators; Lloyd's iteration then
    moves only the interior points, each to the centroid of the region nearest
    it. The interior arranges itself around the boundary row at the same
    spacing, so the whole set is near-hexagonal right up to the edge.

    Warm start: OpenCV k-means on the corridor minus a strip of the width the
    boundary cells take (sqrt(3)/4 h), which is nearly the answer already; the
    exact fixed-boundary iterations then settle the rows next to the edge.
    Returns None when n is too small to have an interior.
    """
    import cv2
    bnd, h = _boundary_points(poly, n)
    if bnd is None:
        return None
    n_in = n - len(bnd)
    m = max(40_000, 40 * n)
    sample = to_corridor(rng.random(m), rng.random(m))
    # Centre the coordinates: the distance expansion below is in float32, and
    # raw mBar values in the hundreds would cost it precision.
    origin = sample.mean(axis=0)
    sample = (sample - origin).astype(np.float32)
    bnd_c = bnd - origin
    sample_sq = (sample ** 2).sum(axis=1)
    near_b = np.full(m, np.inf)
    b32 = bnd_c.astype(np.float32)
    for s0 in range(0, m, 8192):
        d = ((sample[s0:s0 + 8192, None, :] - b32[None, :, :]) ** 2).sum(axis=2)
        near_b[s0:s0 + 8192] = np.sqrt(d.min(axis=1))
    inner = sample[near_b > (np.sqrt(3.0) / 4) * h]
    if len(inner) < n_in:
        return None
    cv2.setRNGSeed(int(seed) % (2 ** 31))
    init = (to_corridor(*_lhs_unit(rng, n_in)) - origin).astype(np.float32)
    labels = _nearest(inner, init, (inner ** 2).sum(axis=1)).astype(np.int32).reshape(-1, 1)
    crit = (cv2.TERM_CRITERIA_MAX_ITER + cv2.TERM_CRITERIA_EPS, 40, 1e-3)
    if n_in > 1:
        _, _, centres = cv2.kmeans(inner, n_in, labels, crit, 1, cv2.KMEANS_USE_INITIAL_LABELS)
    else:
        centres = inner.mean(axis=0, keepdims=True)
    interior = centres.astype(np.float64)
    nb = len(bnd_c)
    for _ in range(iters):
        lab = _nearest(sample, np.vstack([bnd_c, interior]), sample_sq) - nb
        own = lab >= 0
        counts = np.bincount(lab[own], minlength=n_in)
        sx = np.bincount(lab[own], weights=sample[own, 0], minlength=n_in)
        sy = np.bincount(lab[own], weights=sample[own, 1], minlength=n_in)
        has = counts > 0
        moved = np.column_stack([sx[has] / counts[has], sy[has] / counts[has]])
        shift = np.abs(moved - interior[has]).max() if has.any() else 0.0
        interior[has] = moved
        if shift < 1e-3 * h:
            break
    interior += origin
    # The same snap as _cvt: a centroid on a concave stretch can fall outside.
    sample_abs = sample.astype(np.float64) + origin
    lab = _nearest(sample, np.vstack([bnd_c, interior - origin]), sample_sq) - nb
    for k in range(n_in):
        if not point_in_polygon(interior[k], poly):
            members = sample_abs[lab == k]
            if len(members):
                interior[k] = members[int(((members - interior[k]) ** 2).sum(axis=1).argmin())]
    pts = np.vstack([bnd, interior])
    return pts[rng.permutation(n)]


def coverage(points, rows, samples: int = 20_000) -> dict:
    """How well the points cover the corridor, in mBar.

    nn_min / nn_mean: spacing between design points. nn_mean alone rewards
    clumping -- a clumped design has a SMALLER mean nearest-neighbour distance
    -- so it is reported with the minimum and with the largest gap: the
    furthest any corridor point is from its nearest design point.
    """
    pts = np.asarray(points, dtype=np.float64)
    if len(pts) < 2:
        return {"nn_min_mbar": None, "nn_mean_mbar": None, "gap_max_mbar": None}
    best = np.empty(len(pts))
    for start in range(0, len(pts), 512):
        block = pts[start:start + 512]
        d2 = ((block[:, None, :] - pts[None, :, :]) ** 2).sum(axis=2)
        d2[np.arange(len(block)), np.arange(start, start + len(block))] = np.inf
        best[start:start + len(block)] = np.sqrt(d2.min(axis=1))
    rng = np.random.default_rng(0)
    probe = _corridor(rows)(rng.random(samples), rng.random(samples))
    gap = 0.0
    for start in range(0, samples, 2048):
        d2 = ((probe[start:start + 2048, None, :] - pts[None, :, :]) ** 2).sum(axis=2)
        gap = max(gap, float(np.sqrt(d2.min(axis=1)).max()))
    return {"nn_min_mbar": round(float(best.min()), 3),
            "nn_mean_mbar": round(float(best.mean()), 3),
            "gap_max_mbar": round(gap, 3)}


def generate(rows, n: int, seed: int | None = None, design: str = "cvt",
             boundary: bool = True) -> dict:
    """N points, every one inside the corridor.

    `design`:
      "cvt" (default) -- space-filling: near-uniform spacing, no clumps, no
            holes. For a 2-D, all-factors-active response surface this is the
            better design: measured on a real corridor at N = 1000, largest
            gap 15 mBar and no pair closer than ~8 mBar, against 35 mBar and 71
            pairs under 3 mBar for a random LHS.
      "lhs" -- Latin hypercube. Each axis is stratified, but in 2-D the joint
            placement is random, so it clumps; its strength (non-collapsing
            projections when some factors turn out inactive) matters more in
            higher dimensions.

    `boundary` (CVT only, default on): also sample the corridor's outline --
    the measured edges and every vertex -- at the same spacing, instead of
    keeping every point half a spacing inside it. Ignored when N is too small
    to leave any interior points.

    The result also carries `run_points`: the 8 measured vertices followed by
    these points (a point that lands on a vertex is not repeated), and
    `n_vertices`. The vertices are recorded first and characterized like any
    other point.

    Both map the unit square onto the corridor through its cumulative area
    rather than rejection-sampling the bounding box, so the result is exactly
    N points, all valid, and reproducible from the seed.
    """
    rows = validate_rows(rows)
    design = design or "cvt"
    if design not in DESIGNS:
        raise LhsError(f"design must be one of {', '.join(DESIGNS)}")
    try:
        n = int(n)
    except (TypeError, ValueError):
        raise LhsError("N must be an integer")
    limit = CVT_MAX_POINTS if design == "cvt" else MAX_POINTS
    if not 1 <= n <= limit:
        raise LhsError(f"N must be between 1 and {limit} for this design")
    if seed is None or seed == "":
        seed = int(np.random.SeedSequence().entropy % (2 ** 31))
    try:
        seed = int(seed)
    except (TypeError, ValueError):
        raise LhsError("seed must be an integer")
    rng = np.random.default_rng(seed)
    to_corridor = _corridor(rows)
    poly = polygon(rows)
    with_boundary = False
    if design == "cvt" and n >= 2:
        pts = _cvt_boundary(to_corridor, rng, n, seed, poly) if boundary else None
        with_boundary = pts is not None
        if pts is None:
            pts = _cvt(to_corridor, rng, n, seed, poly)
        method = CVT_BOUNDARY_METHOD if with_boundary else CVT_METHOD
    else:
        pts = to_corridor(*_lhs_unit(rng, n))
        method = METHOD
    pts = np.round(pts, 2)
    run, n_vertices = with_vertices(pts.tolist(), rows)
    return {"rows": rows, "polygon": poly, "seed": seed, "n": n,
            "design": design, "method": method, "boundary": with_boundary,
            # `points` is the sampling design (exactly N); `run_points` is what
            # is recorded: the vertices first, then the design.
            "points": pts.tolist(), "run_points": run, "n_vertices": n_vertices,
            **coverage(np.array(run), rows)}


# ── Persistence ──────────────────────────────────────────────────────────

def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _atomic_write(path: Path, text: str) -> None:
    atomic_write_text(path, text)


def new_config(root: Path, gen: dict, *, water_channel: int, oil_channel: int,
               record: dict, tracker: dict) -> dict:
    return {
        "program": PROGRAM, "schema": SCHEMA,
        "created": _now_iso(), "updated": _now_iso(),
        "root": str(root),
        "pumps": {"water_channel": int(water_channel), "oil_channel": int(oil_channel)},
        "rows": gen["rows"], "polygon": gen["polygon"],
        "lhs": {"n": gen["n"], "n_vertices": int(gen.get("n_vertices") or 0),
                "seed": gen["seed"],
                "design": gen.get("design", "lhs"), "method": gen.get("method", METHOD),
                "boundary": bool(gen.get("boundary", False)),
                "nn_min_mbar": gen.get("nn_min_mbar"),
                "nn_mean_mbar": gen.get("nn_mean_mbar"),
                "gap_max_mbar": gen.get("gap_max_mbar")},
        "record": record, "tracker": tracker,
        "sessions": [],
        "points": [{"i": i, "kind": KIND_VERTEX if i < int(gen.get("n_vertices") or 0)
                    else KIND_SAMPLE, "P_w": p[0], "P_o": p[1], "done": False,
                    "folder": None, "completed_at": None, "results": None}
                   for i, p in enumerate(gen["points"])],
    }


def save_config(root: Path, cfg: dict) -> None:
    """config.json and its CSV mirror. Both are rewritten whole each time; at a
    few thousand rows that is milliseconds, and it keeps them consistent."""
    cfg["updated"] = _now_iso()
    _atomic_write(root / CONFIG_NAME, json.dumps(cfg, indent=2))

    def write_csv(f):
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for p in cfg["points"]:
            res = p.get("results") or {}
            writer.writerow({
                "i": p["i"], "kind": p.get("kind") or KIND_SAMPLE, "P_w": p["P_w"], "P_o": p["P_o"], "done": int(bool(p["done"])),
                "folder": p.get("folder") or "", "completed_at": p.get("completed_at") or "",
                **{k: ("" if res.get(k) is None else res.get(k)) for k in CSV_FIELDS[7:]}})

    atomic_write(root / POINTS_CSV, write_csv, newline="")


def load_config(path) -> tuple[Path, dict]:
    """Read a run's config.json (or the folder holding it) for resuming.

    A point marked done whose folder or results.json has gone missing is
    reset to pending, so it is re-recorded rather than silently skipped.
    """
    path = Path(path).expanduser()
    if path.is_dir():
        path = path / CONFIG_NAME
    if not path.is_file():
        raise LhsError(f"no {CONFIG_NAME} at {path}")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LhsError(f"cannot read {path}: {exc}")
    if cfg.get("program") != PROGRAM or not isinstance(cfg.get("points"), list):
        raise LhsError(f"{path} is not a Spontaneous Characterization config")
    root = path.parent
    cfg["root"] = str(root)
    for p in cfg["points"]:
        p.setdefault("kind", KIND_SAMPLE)      # configs from before vertices were recorded
        if p.get("done"):
            folder = p.get("folder")
            if not folder or not (root / folder / RESULTS_NAME).is_file():
                p.update(done=False, folder=None, completed_at=None, results=None)
    return root, cfg


def same_plan(cfg: dict, gen_rows, points) -> bool:
    """Whether a request describes the run already saved in `cfg`."""
    try:
        rows = validate_rows(gen_rows)
    except LhsError:
        return False
    if [[r["P_w"], r["P_o_low"], r["P_o_high"]] for r in rows] != \
            [[r["P_w"], r["P_o_low"], r["P_o_high"]] for r in cfg["rows"]]:
        return False
    saved = [(round(p["P_w"], 2), round(p["P_o"], 2)) for p in cfg["points"]]
    given = [(round(float(p[0]), 2), round(float(p[1]), 2)) for p in points]
    return saved == given


# ── Runner ───────────────────────────────────────────────────────────────

@dataclass
class RunnerHooks:
    """What the runner needs from the app. Injected so this module stays pure."""
    set_pressures: Callable[[float, float], None]
    read_pressures: Callable[[], tuple]
    reset_tracker: Callable[[], bool]
    tracker_stats: Callable[[float], dict | None]
    start_recording: Callable[[Path], Awaitable[dict]]
    stop_recording: Callable[[], Awaitable[dict]]
    log: Callable[[str, str], None] = lambda msg, level="INFO": None


class LhsRunner:
    """Visits every pending point of one run, in the generated (random) order.

    Running the points in their random order rather than sorted decorrelates
    slow drift and pressure hysteresis from the pressures themselves.

    One task at a time. Stop is cooperative: it ends the current wait, cleanly
    finalises any recording in flight, and leaves that point pending so a
    resume re-records it. Pressures are left at the last setpoint, never
    zeroed, so stopping cannot cause a backflow transient.
    """

    def __init__(self):
        self.root: Path | None = None
        self.cfg: dict | None = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self.phase = "idle"
        self.current: int | None = None
        self.phase_ends: float | None = None
        self.error: str | None = None
        self.last_result: dict | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def status(self) -> dict:
        pts = (self.cfg or {}).get("points", [])
        cur = pts[self.current] if self.current is not None and self.current < len(pts) else None
        remaining = None
        if self.phase_ends is not None:
            remaining = max(0.0, round(self.phase_ends - time.monotonic(), 1))
        return {"running": self.running, "phase": self.phase,
                "root": str(self.root) if self.root else None,
                "index": self.current, "total": len(pts),
                "done_count": sum(1 for p in pts if p.get("done")),
                "done": [p["i"] for p in pts if p.get("done")],
                "vertices_done": sum(1 for p in pts if p.get("done") and p.get("kind") == KIND_VERTEX),
                "vertices_total": sum(1 for p in pts if p.get("kind") == KIND_VERTEX),
                "current": None if cur is None else {"i": cur["i"], "P_w": cur["P_w"], "P_o": cur["P_o"],
                                                     "kind": cur.get("kind") or KIND_SAMPLE},
                "remaining_s": remaining, "error": self.error,
                "last_result": self.last_result}

    def start(self, root: Path, cfg: dict, hooks: RunnerHooks) -> None:
        if self.running:
            raise LhsError("a characterization run is already in progress")
        self.root, self.cfg, self.error, self.last_result = root, cfg, None, None
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(hooks))

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            try:
                await self._task
            except Exception:
                pass

    async def _wait(self, seconds: float) -> bool:
        """Sleep, unless asked to stop first. True means the wait completed."""
        self.phase_ends = time.monotonic() + seconds
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=max(0.0, seconds))
            return False
        except asyncio.TimeoutError:
            return True
        finally:
            self.phase_ends = None

    async def _run(self, hooks: RunnerHooks) -> None:
        cfg, root = self.cfg, self.root
        rec = cfg["record"]
        duration, settle = float(rec["duration_s"]), float(rec["settle_s"])
        try:
            # The vertices go first, whatever order the file lists them in (a
            # stable sort keeps every group's own, random, order).
            order = sorted(cfg["points"], key=lambda q: q.get("kind") != KIND_VERTEX)
            for p in order:
                if p.get("done"):
                    continue
                if self._stop.is_set():
                    break
                self.current = p["i"]
                pw, po = float(p["P_w"]), float(p["P_o"])
                self.phase = "settling"
                hooks.set_pressures(pw, po)
                if not await self._wait(settle):
                    break
                if not hooks.reset_tracker():
                    raise LhsError(f"tracker {(cfg.get('tracker') or {}).get('name')!r} no longer exists")
                started = time.monotonic()
                read_a = hooks.read_pressures()
                folder = _point_folder(root, pw, po)
                self.phase = "recording"
                await hooks.start_recording(folder)
                completed = await self._wait(duration)
                read_b = hooks.read_pressures()
                elapsed = time.monotonic() - started
                stats = hooks.tracker_stats(elapsed) or {}
                self.phase = "finalizing"
                stop_resp = await hooks.stop_recording()
                if not completed:
                    hooks.log(f"Characterization stopped during point {p['i']}; it stays pending")
                    break
                if stop_resp and stop_resp.get("ok") is False:
                    raise LhsError(f"recording failed at point {p['i']}: "
                                   f"{stop_resp.get('error') or 'unknown error'}")
                results = {"i": p["i"], "kind": p.get("kind") or KIND_SAMPLE,
                           "P_w": pw, "P_o": po,
                           "duration_s": round(elapsed, 3),
                           "droplet_count": stats.get("droplet_count"),
                           "arrivals": stats.get("arrivals"),
                           # The measurements stay in px as the tracker saw them,
                           # with the same values in um beside them at the um/px
                           # used (null when that objective is uncalibrated).
                           "avg_size_px": stats.get("avg_size_px"),
                           "avg_size_um": stats.get("avg_size_um"),
                           "avg_velocity_px_s": stats.get("avg_velocity_px_s"),
                           "avg_velocity_um_s": stats.get("avg_velocity_um_s"),
                           "frequency_hz": stats.get("frequency_hz"),
                           "frequency_method": stats.get("frequency_method"),
                           "size_source": stats.get("size_source"),
                           "avg_pair_size_px": stats.get("avg_pair_size_px"),
                           "avg_pair_size_um": stats.get("avg_pair_size_um"),
                           "magnification": stats.get("magnification"),
                           "um_per_px": stats.get("um_per_px"),
                           "channel_width_px": stats.get("channel_width_px"),
                           "channel_width_um": stats.get("channel_width_um"),
                           "depth_um": stats.get("depth_um"),
                           "flow_rate_um3_s": stats.get("flow_rate_um3_s"),
                           "flow_rate_nl_min": stats.get("flow_rate_nl_min"),
                           "avg_volume_nl": stats.get("avg_volume_nl"),
                           "partial_discards": stats.get("partial_discards"),
                           "P_w_read": _mean_read(read_a, read_b, 0),
                           "P_o_read": _mean_read(read_a, read_b, 1),
                           "units": {"pressure": "mBar", "size_px": "px",
                                     "velocity_px_s": "px/s", "size_um": "um",
                                     "velocity_um_s": "um/s", "frequency": "Hz",
                                     "channel_width": "um", "depth": "um",
                                     "flow_rate_um3_s": "um^3/s",
                                     "flow_rate_nl_min": "nL/min", "volume_nl": "nL"},
                           "tracker": (cfg.get("tracker") or {}).get("name")}
                _atomic_write(folder / RESULTS_NAME, json.dumps(results, indent=2))
                p.update(done=True, folder=folder.name, completed_at=_now_iso(),
                         results=results)
                save_config(root, cfg)
                self.last_result = results
            else:
                self.phase = "done"
                self.current = None
                hooks.log("Characterization run complete")
                return
            self.phase = "stopped"
        except Exception as exc:
            self.phase = "error"
            self.error = str(getattr(exc, "detail", None) or exc)
            hooks.log(f"Characterization run failed: {self.error}", "ERROR")
            # Never leave the recorder running after a failure.
            try:
                await hooks.stop_recording()
            except Exception:
                pass
        finally:
            self.phase_ends = None


def _point_folder(root: Path, pw: float, po: float) -> Path:
    """`<root>/Pw<P_w>_Po<P_o>_<timestamp>`, suffixed if that second is taken."""
    stem = f"Pw{pw:.1f}_Po{po:.1f}_{time.strftime('%Y%m%d-%H%M%S')}"
    folder, k = root / stem, 1
    while folder.exists():
        folder, k = root / f"{stem}-{k}", k + 1
    return folder


def _mean_read(a, b, k):
    vals = [r[k] for r in (a, b) if r and r[k] is not None]
    return round(float(np.mean(vals)), 3) if vals else None
