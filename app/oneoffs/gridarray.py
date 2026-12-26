"""Array-wise (hybrid): a grid of cells on the slide, a script run in each.

The grid lies in the stage's X-Z plane (X across, Z up and down). Y is the
slide-to-emitter distance and is a parameter, never a grid axis. The origin is
soft: the stage position stored when Set origin was pressed, added to every
cell. The firmware zero is never touched.

Three jobs, one at a time: a script in one cell by hand (manual), a script
across a selection with per-cell variable values (automatic), and the four
corner alignment markers or a word sprayed the same way (text). Everything that happens in a cell is appended to
`grid_data.json` in the workspace folder, with perf_counter_ns times.

Everything outside the logic (running a script, moving, the clock, the clip
recorder) is injected, so it is testable with fakes.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import random
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..commands import (CommandError, bind_vars, script_npv, script_vars, strip_npv,
                        validate_command, var_units)
from .strokefont import FONT

KIND = "array_hybrid"
VERSION = 1
FILE = "grid_data.json"
MAX_SIDE = 200
# "Arrived" means ON the target. The stage reports whole steps, so anything
# under one step is exact. It was 1.0, and on the rig every move was declared
# done one step early, with the last step still to come.
ARRIVE_TOL_STEPS = 0.5
AT_CELL_TOL_STEPS = 2.0     # a manual run needs the stage this close to its cell
POLL_S = 0.02
CORNERS = ("a", "b", "c", "d")   # (first col, first row), (last, first), (first, last), (last, last)


class GridError(ValueError):
    pass


def _num(raw: dict, key: str, lo=None, hi=None, default=None, integer=False):
    value = raw.get(key, default)
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise GridError(f"{key} must be a number")
    if value != value or value in (float("inf"), float("-inf")):
        raise GridError(f"{key} must be a finite number")
    if integer:
        if value != int(value):
            raise GridError(f"{key} must be a whole number")
        value = int(value)
    if lo is not None and value < lo:
        raise GridError(f"{key} must be at least {lo:g}")
    if hi is not None and value > hi:
        raise GridError(f"{key} must be at most {hi:g}")
    return value


def clean_grid(raw: dict | None) -> dict:
    """Validate a grid definition. Bad input is an error, never clamped."""
    raw = raw or {}
    origin = raw.get("origin_steps") or {}
    grid = {
        "origin_steps": {a: _num(origin, a, default=0) for a in ("x", "y", "z")},
        "dir_x": _num(raw, "dir_x", default=1), "dir_z": _num(raw, "dir_z", default=1),
        "pitch_x_um": _num(raw, "pitch_x_um", default=500),
        "pitch_z_um": _num(raw, "pitch_z_um", default=500),
        "rows": _num(raw, "rows", 1, MAX_SIDE, default=1, integer=True),
        "cols": _num(raw, "cols", 1, MAX_SIDE, default=1, integer=True),
        "um_per_step": _num(raw, "um_per_step", default=0.62),
        "axes": {"columns": "x", "rows": "z", "distance": "y"},
        # The slide's tilt across the columns: the emitter-to-slide gap measured
        # by hand at column 0 and at the last column. Blank = no correction.
        "gap_left_um": _num(raw, "gap_left_um", 0) if raw.get("gap_left_um") is not None else None,
        "gap_right_um": _num(raw, "gap_right_um", 0) if raw.get("gap_right_um") is not None else None,
    }
    # Where a centered grid came from: the workspace's bottom-left corner.
    corner = raw.get("workspace_origin_steps")
    grid["workspace_origin_steps"] = {a: _num(corner, a) for a in ("x", "z")} if corner else None
    grid["centered"] = bool(raw.get("centered"))
    # The gaps as typed, at the workspace's edges; the two above were worked out
    # from them by the page. Kept only to show them again.
    edge = raw.get("edge_gaps_um")
    grid["edge_gaps_um"] = [None if v is None else _num({"gap": v}, "gap") for v in edge[:2]] if edge else None
    # The column-0 gap alone is fine: kV/cm needs it, and it says nothing of tilt.
    if grid["gap_left_um"] is None and grid["gap_right_um"] is not None:
        raise GridError("Set the column-0 gap too, or neither")
    for key in ("dir_x", "dir_z"):
        if grid[key] not in (1, -1):
            raise GridError(f"{key} must be 1 or -1")
        grid[key] = int(grid[key])
    for key in ("pitch_x_um", "pitch_z_um", "um_per_step"):
        if grid[key] <= 0:
            raise GridError(f"{key} must be greater than 0")
    return grid


def cell_key(row: int, col: int) -> str:
    return f"r{row}c{col}"


def parse_key(key: str) -> tuple[int, int]:
    try:
        r, c = str(key)[1:].split("c")
        return int(r), int(c)
    except ValueError:
        raise GridError(f"Bad cell {key!r}")


def in_grid(grid: dict, row: int, col: int) -> bool:
    return 0 <= row < grid["rows"] and 0 <= col < grid["cols"]


def to_steps(grid: dict, u_um: float, v_um: float) -> dict:
    """Grid microns (u along the columns, v along the rows) -> stage X, Z steps.
    Rounded from the exact value each time, so rounding never accumulates."""
    o, ups = grid["origin_steps"], grid["um_per_step"]
    return {"x": round(o["x"] + grid["dir_x"] * u_um / ups),
            "z": round(o["z"] + grid["dir_z"] * v_um / ups)}


def cell_um(grid: dict, row: int, col: int) -> tuple[float, float]:
    return col * grid["pitch_x_um"], row * grid["pitch_z_um"]


def cell_steps(grid: dict, row: int, col: int) -> dict:
    return to_steps(grid, *cell_um(grid, row, col))


def tilt_um(grid: dict, u_um: float) -> float:
    """+Y (further) to add at u microns along the columns so the gap stays what
    it is at column 0. The tilt is taken as a straight line between the two
    measured gaps."""
    left, right = grid.get("gap_left_um"), grid.get("gap_right_um")
    span = (grid["cols"] - 1) * grid["pitch_x_um"]
    if left is None or right is None or span <= 0:
        return 0.0
    return (left - right) * u_um / span


def cell_tilt_um(grid: dict, col: int) -> float:
    return tilt_um(grid, col * grid["pitch_x_um"])


def tilt_body(body: list, dy_um: float, um_per_step: float) -> list:
    """The script with every absolute Y move (move_abs, move_wait) shifted by
    dy_um, in that move's own unit. Relative moves need nothing."""
    if not dy_um:
        return body
    def one(cmd):
        name, v = next(iter(cmd.items()))
        if name == "loop" and isinstance(v, dict):
            return {name: {**v, "commands": [one(c) for c in v.get("commands", [])]}}
        if name in ("move_abs", "move_wait") and isinstance(v, dict) and v.get("axis") == "y":
            d = dy_um if v.get("unit") == "um" else dy_um / um_per_step
            return {name: {**v, "distance": round(float(v["distance"]) + d, 3)}}
        return cmd
    return [one(c) for c in body]


def totals_um(grid: dict) -> tuple[float, float]:
    return (grid["cols"] - 1) * grid["pitch_x_um"], (grid["rows"] - 1) * grid["pitch_z_um"]


_SHAPE = ("origin_steps", "dir_x", "dir_z", "pitch_x_um", "pitch_z_um", "um_per_step")


def destructive(old: dict | None, new: dict, used: list[str]) -> bool:
    """Would going from `old` to `new` orphan a cell that has runs? Moving the
    origin, a direction, a pitch or the calibration moves every cell; shrinking
    is only a problem when a used cell falls outside."""
    if old is None or not used:
        return False
    if any(old[k] != new[k] for k in _SHAPE):
        return True
    return any(not in_grid(new, *parse_key(k)) for k in used)


# ── the automatic plan ──────────────────────────────────────────
def order_cells(keys, first: str = "rows", serpentine: bool = True) -> list[tuple[int, int]]:
    """The visiting order. `first="rows"` finishes a row before the next;
    serpentine reverses every other line so the stage never flies back."""
    cells = sorted({parse_key(k) for k in keys})
    major = 0 if first == "rows" else 1
    lines: dict[int, list] = {}
    for cell in cells:
        lines.setdefault(cell[major], []).append(cell)
    out = []
    for i, line_key in enumerate(sorted(lines)):
        line = sorted(lines[line_key], key=lambda c: c[1 - major])
        out.extend(reversed(line) if (serpentine and i % 2) else line)
    return out


def clean_waits(raw: dict | None) -> dict:
    raw = raw or {}
    return {k: _num(raw, k, 0, 3_600_000, default=0) for k in ("settle", "cell", "row", "col")}


def wait_after(waits: dict, cell, nxt) -> float:
    """ms to wait at `cell` after its script. The parts add, so none can hide
    another: every cell gets `cell`; a row change adds `row`, a column change
    adds `col`. The last cell (no `nxt`) gets `cell` only."""
    ms = waits["cell"]
    if nxt is not None:
        ms += (waits["row"] if nxt[0] != cell[0] else 0) + (waits["col"] if nxt[1] != cell[1] else 0)
    return ms


def clean_ramp(raw: dict | None, name: str) -> dict:
    """{base, d_col, d_row}: value at (row, col) = base + d_col*col + d_row*row."""
    raw = {} if raw is None else raw
    if not isinstance(raw, dict):
        raise GridError(f"{name} must be an object")
    try:
        return {k: _num(raw, k, default=0) for k in ("base", "d_col", "d_row")}
    except GridError as exc:
        raise GridError(f"{name}: {exc}")


def ramp_value(ramp: dict, row: int, col: int) -> float:
    return ramp["base"] + ramp["d_col"] * col + ramp["d_row"] * row


def clean_field(raw: dict | None, grid: dict) -> dict | None:
    """Y given as a field: {kv, gap_um}, or None when it is given in microns."""
    if not raw:
        return None
    gap = grid.get("gap_left_um")
    if not gap:
        raise GridError("kV/cm needs the emitter-to-slide distance: enter Gap c0 and Apply grid")
    kv = _num(raw, "kv", default=0)
    if kv <= 0:
        raise GridError("kV/cm needs the voltage: enter the kV")
    return {"kv": kv, "gap_um": gap}


def field_y_um(field: dict, kv_cm: float) -> float:
    """The Y that gives this field, taking it as V / d (flat plates) with d the
    column-0 gap + Y."""
    if kv_cm <= 0:
        raise GridError(f"kV/cm must be above 0 in every cell (one is {kv_cm:g})")
    return field["kv"] * 1e4 / kv_cm - field["gap_um"]


def plan_cell(grid: dict, body: list, ramps: dict, y_um: dict, row: int, col: int) -> dict:
    """What a cell will get on a ramp: see bind_cell."""
    values = {name: ramp_value(ramps[name], row, col) for name in script_vars(body)
              if name in ramps}
    return bind_cell(grid, body, values, ramp_value(y_um, row, col), row, col)


def bind_cell(grid: dict, body: list, values: dict, y: float, row: int, col: int) -> dict:
    """What a cell will get: its variable values (the script's non-programmable
    ones included, so they are recorded like the rest), its Y, and the script
    with the numbers in. Raises GridError when the bound script would be refused."""
    values = {**script_npv(body), **values}
    try:
        bound = bind_vars(body, values)
    except CommandError as exc:
        raise GridError(f"{cell_key(row, col)}: {exc}")
    tilt = cell_tilt_um(grid, col)
    target = cell_steps(grid, row, col)
    target["y"] = round(grid["origin_steps"]["y"] + (y + tilt) / grid["um_per_step"])
    return {"vars": values, "y_um": y, "tilt_um": tilt, "target_steps": target,
            "body": tilt_body(bound, tilt, grid["um_per_step"])}


# ── Latin hypercube over the selection ──────────────────────────
LHS_TRIES = 30
LHS_MAXIMIN_N = 500


def clean_lhs(raw: dict | None, names: list[str]) -> dict:
    """{vars: {name: {vary, min, max}}, y_um: {...}, replicates, seed}. A name
    that is not varied keeps `min` as its one value. A blank seed picks one."""
    raw = raw or {}
    given = raw.get("vars") or {}

    def one(r, name):
        if not isinstance(r, dict):
            raise GridError(f"Set a value for variable {name}")
        try:
            lo, vary = _num(r, "min", default=0), bool(r.get("vary"))
            hi = _num(r, "max", default=lo) if vary else lo
        except GridError as exc:
            raise GridError(f"{name}: {exc}")
        if hi < lo:
            raise GridError(f"{name}: max is below min")
        return {"vary": vary, "min": lo, "max": hi}

    out = {"vars": {n: one(given.get(n), n) for n in names},
           "y_um": one(raw.get("y_um") or {"min": 0}, "Y"),
           "replicates": _num(raw, "replicates", 1, 10_000, default=1, integer=True)}
    blank = raw.get("seed") in (None, "")
    out["seed"] = random.SystemRandom().randrange(2 ** 31) if blank else _num(raw, "seed", 0, integer=True)
    return out


def lhs_unit(n: int, d: int, rng) -> "np.ndarray":
    """n points in [0, 1)^d, exactly one in each of n strata on every axis.
    Best of LHS_TRIES by the smallest pairwise distance (maximin), because a
    plain LHS stratifies each axis but can still clump jointly.
    ponytail: the maximin pass is O(n^2) memory; past LHS_MAXIMIN_N it is one
    plain LHS. A CVT (as in lhs_spontaneous) if big designs need better."""
    import numpy as np
    best, score = None, -1.0
    for _ in range(LHS_TRIES if 2 <= n <= LHS_MAXIMIN_N else 1):
        u = np.stack([(rng.permutation(n) + rng.random(n)) / n for _ in range(d)], axis=1)
        if n < 2 or n > LHS_MAXIMIN_N:
            return u
        dist = ((u[:, None, :] - u[None, :, :]) ** 2).sum(-1)
        np.fill_diagonal(dist, np.inf)
        if dist.min() > score:
            best, score = u, float(dist.min())
    return best


def lhs_design(keys, lhs: dict, ints=frozenset()) -> dict:
    """Spread the selected cells over the varied ranges: n = cells // replicates
    LHS points, each run in `replicates` cells. Points and replicates are dealt
    to cells at random, so neither a cell's place on the slide nor when it is
    visited follows its values. The cells left over (cells % replicates) are
    not run. Same cells, settings and seed: the same design."""
    import numpy as np
    keys = sorted({cell_key(*parse_key(k)) for k in keys}, key=parse_key)
    reps = lhs["replicates"]
    n = len(keys) // reps
    if n < 1:
        raise GridError(f"{reps} replicates need at least {reps} selected cells")
    specs = {**{("v", k): s for k, s in lhs["vars"].items()}, ("y", "y_um"): lhs["y_um"]}
    varied = [k for k, s in specs.items() if s["vary"]]
    if not varied:
        raise GridError("Tick at least one variable to vary")
    rng = np.random.default_rng(lhs["seed"])
    u = lhs_unit(n, len(varied), rng)
    points = []
    for i in range(n):
        val = {k: s["min"] for k, s in specs.items()}
        for j, k in enumerate(varied):
            s = specs[k]
            v = s["min"] + float(u[i, j]) * (s["max"] - s["min"])
            val[k] = float(round(v)) if k[0] == "v" and k[1] in ints else v
        points.append({"vars": {k[1]: v for k, v in val.items() if k[0] == "v"},
                       "y_um": val[("y", "y_um")]})
    order = [keys[i] for i in rng.permutation(len(keys))]
    assign = {order[i]: [i % n, i // n] for i in range(n * reps)}
    return {"n_points": n, "varied": [k[1] for k in varied], "points": points,
            "assign": assign, "unused": sorted(order[n * reps:], key=parse_key)}


def _dist(value: dict):
    return f"{value['distance']:g} µm" if value.get("unit") == "um" else value["distance"]


def step_row(name: str, value: dict, t_ns: int | None = None) -> dict:
    """One line of a cell's timeline: time, cmd, target, value."""
    if name in ("set_pressure", "zero_pressure"):
        target, val = value["channel"], value.get("pressure", 0.0)
    elif name in ("wait", "pred_wait"):
        target, val = None, value["ms"]
    elif name == "trigger":
        target, val = value["tracker"], value["edge"]
    elif name == "set_stage":
        target = value["axis"]
        val = " ".join(f"{k}={value[k]:g}" for k in ("speed", "accel", "stepsize") if k in value)
    elif name == "stage_zero":
        target, val = value["axis"], None
    elif name in ("move_abs", "move_rel", "move_wait"):
        target, val = value["axis"], _dist(value)
    else:                                   # move_x / move_y / move_z
        target, val = name.removeprefix("move_"), _dist(value)
    return {"t_ns": t_ns, "cmd": name, "target": target, "value": val}


def flatten(body: list) -> list[dict]:
    """The step rows a script will produce, loops expanded, without times."""
    rows = []
    for cmd in strip_npv(body):
        name, value = validate_command(cmd)
        if name == "loop":
            for _ in range(int(value["count"])):
                rows.extend(flatten(value["commands"]))
        else:
            rows.append(step_row(name, value))
    return rows


# ── alignment markers ───────────────────────────────────────────
MAX_HATCH_LINES = 300


def clean_markers(raw: dict | None) -> dict:
    raw = {k: v for k, v in (raw or {}).items() if v is not None}
    out = {"offset_um": _num(raw, "offset_um", default=500),
           "length_um": _num(raw, "length_um", default=1000),
           "channel": _num(raw, "channel", 1, default=1, integer=True),
           "pressure": _num(raw, "pressure", 0, default=0),
           "y_um": _num(raw, "y_um", default=0),
           # 0 thick: one line, as it always was. No speed: as set in the Stage tab.
           "thickness_um": _num(raw, "thickness_um", 0, default=0),
           "hatch_um": _num(raw, "hatch_um", default=50),
           "speed_um_s": _num(raw, "speed_um_s") if "speed_um_s" in raw else None}
    if out["speed_um_s"] is not None and out["speed_um_s"] <= 0:
        raise GridError("The spray Speed must be greater than 0")
    if out["hatch_um"] <= 0:
        raise GridError("The hatch spacing must be greater than 0")
    if max(out["thickness_um"], out["length_um"] if out["thickness_um"] else 0) / out["hatch_um"] > MAX_HATCH_LINES:
        raise GridError(f"The hatch is too fine: more than {MAX_HATCH_LINES} lines")
    if out["offset_um"] <= 0:
        raise GridError("offset_um must be greater than 0 (the legs would run through the outer cells)")
    if out["length_um"] <= 0:
        raise GridError("length_um must be greater than 0")
    if out["pressure"] <= 0:
        # It was allowed, and on the rig a 0 left the marker Pressure field at
        # its default: the pump clicked to 0 mBar at every corner, nothing sprayed.
        raise GridError("Set the spray Pressure (mBar): at 0 nothing sprays")
    return out


def triangle_corner(grid: dict) -> str:
    """The corner the preview draws top-left: the first column, and the top row.
    Rows follow the stage (-Z moves it down, so later rows are higher up), so
    that is the first row for +Z and the last row for -Z."""
    return "a" if grid["dir_z"] > 0 else "c"


def marker_paths_um(grid: dict, offset_um: float, length_um: float,
                    thickness_um: float = 0.0, hatch_um: float = 50.0) -> dict:
    """Each corner's L, in grid microns: [far end of leg A, corner, far end of
    leg B]. The corner sits `offset` outside the box of cell centres on both
    axes; the legs run back along the box edges, so the L opens toward the grid.
    The top-left one is closed into a triangle: it says which way round to hold
    the slide.

    With a thickness each marker is hatch-filled, as one unbroken path: the L is
    repeated every `hatch` microns outward (never toward the cells), outermost
    first, and the top-left one's corner is then filled with a solid triangle.
    That triangle's legs stop at 1.3 x offset: at 2 x offset its long side would
    run through the corner cell. (app.js gridMarkerPaths draws the same.)"""
    width, height = totals_um(grid)
    paths = {}
    if thickness_um > 0:
        n = int(thickness_um / hatch_um + 1e-9) + 1
        for name, (su, sv) in zip(CORNERS, ((-1, -1), (1, -1), (-1, 1), (1, 1))):
            u = (width if su > 0 else 0.0) + su * offset_um
            v = (height if sv > 0 else 0.0) + sv * offset_um
            pts = []
            for k in range(n - 1, -1, -1):
                d = k * hatch_um
                leg = [(u + su * d, v - sv * length_um), (u + su * d, v + sv * d),
                       (u - su * length_um, v + sv * d)]
                pts += leg if k % 2 == 0 else leg[::-1]     # k = 0 ends at leg A's far end
            if name == triangle_corner(grid):
                g = min(length_um, 1.3 * offset_um)
                pts.append((u, v))
                for j in range(1, int(g / hatch_um + 1e-9) + 1):
                    d = j * hatch_um
                    row = [(u, v - sv * d), (u - su * (g - d), v - sv * d)]
                    pts += row if j % 2 else row[::-1]
            paths[name] = pts
        return paths
    for name, (su, sv) in zip(CORNERS, ((-1, -1), (1, -1), (-1, 1), (1, 1))):
        u = (width if su > 0 else 0.0) + su * offset_um
        v = (height if sv > 0 else 0.0) + sv * offset_um
        paths[name] = [(u - su * length_um, v), (u, v), (u, v - sv * length_um)]
    closed = paths[triangle_corner(grid)]
    closed.append(closed[0])
    return paths


# ── workspace ───────────────────────────────────────────────────
WORKSPACE_CORNERS = ("1", "2", "3", "4")
WORKSPACE_TOL_STEPS = 10.0      # a cell on the boundary is inside


def workspace_polygon(corners: dict) -> list[tuple[float, float]]:
    """The area the operator marked, as stage (x, z) steps going round. The
    corners can be set in any order: four (the fourth is worked out, see
    complete_corners) give the shape they make, two the box around them."""
    pts = sorted({(float(c["x"]), float(c["z"])) for c in corners.values()})
    if len(pts) < 2:
        return []
    if len(pts) < 4:
        x, z = [q[0] for q in pts], [q[1] for q in pts]
        return [(min(x), min(z)), (max(x), min(z)), (max(x), max(z)), (min(x), max(z))]

    def half(points):                   # convex hull, one side
        out = []
        for q in points:
            while len(out) >= 2 and ((out[-1][0] - out[-2][0]) * (q[1] - out[-2][1])
                                     <= (out[-1][1] - out[-2][1]) * (q[0] - out[-2][0])):
                out.pop()
            out.append(q)
        return out[:-1]
    return half(pts) + half(pts[::-1])


def complete_corners(corners: dict) -> dict:
    """With three corners marked, the fourth: across from the one the other two
    are furthest apart around (the square corner). It is worked out again
    whenever a marked one changes; marking it by hand makes it one of them."""
    marked = {n: c for n, c in corners.items() if not c.get("auto")}
    if len(marked) != 3:
        return marked
    pts = list(marked.values())
    gap = lambda p, q: (p["x"] - q["x"]) ** 2 + (p["z"] - q["z"]) ** 2
    i = max(range(3), key=lambda i: gap(pts[i - 1], pts[i - 2]))
    a, b, square = pts[i - 1], pts[i - 2], pts[i]
    name = next(n for n in WORKSPACE_CORNERS if n not in marked)
    return {**marked, name: {**{k: a[k] + b[k] - square[k] for k in ("x", "z")}, "auto": True}}


def middle(poly: list) -> tuple[float, float]:
    return tuple(sum(q[i] for q in poly) / len(poly) for i in (0, 1))


def center_in(poly: list, raw: dict, y: float) -> dict:
    """The grid `raw` describes, moved to the middle of the workspace, with Y as
    given. Its reference is the workspace's bottom-left corner as the preview
    draws it: first column to the left, and up is -Z."""
    grid = clean_grid({**raw, "origin_steps": {}})
    w, h = totals_um(grid)
    ups = grid["um_per_step"]
    cx, cz = middle(poly)
    left = min(poly, key=lambda q: grid["dir_x"] * q[0] - q[1])
    return {**raw, "centered": True, "workspace_origin_steps": {"x": left[0], "z": left[1]},
            "origin_steps": {"x": round(cx - grid["dir_x"] * w / 2 / ups), "y": y,
                             "z": round(cz - grid["dir_z"] * h / 2 / ups)}}


def in_workspace(poly: list, x: float, z: float) -> bool:
    """Inside (or within WORKSPACE_TOL_STEPS of) the polygon; no polygon holds everything."""
    for (ax, az), (bx, bz) in zip(poly, poly[1:] + poly[:1]):
        length = ((bx - ax) ** 2 + (bz - az) ** 2) ** 0.5
        if length and ((bx - ax) * (z - az) - (bz - az) * (x - ax)) / length < -WORKSPACE_TOL_STEPS:
            return False
    return True


# ── several arrays ──────────────────────────────────────────────
MAX_ARRAYS = 12


def clean_layout(raw: dict | None) -> dict:
    """{count, margin_um, spacing_um, side}: `count` copies of the grid side by
    side along `side` ("auto": the workspace's longer one), each with its own
    four markers. Margin: workspace edge to the nearest marker. Spacing:
    between neighbouring arrays' markers."""
    raw = {k: v for k, v in (raw or {}).items() if v not in (None, "")}
    out = {"count": _num(raw, "count", 1, MAX_ARRAYS, default=3, integer=True),
           "margin_um": _num(raw, "margin_um", 0, default=1000),
           "spacing_um": _num(raw, "spacing_um", 0, default=2000),
           "side": raw.get("side", "auto")}
    if out["side"] not in ("auto", "x", "z"):
        raise GridError("side must be auto, x or z")
    return out


def marker_geometry(raw: dict | None) -> dict:
    """The marker settings that make up an array's size; nothing about spraying."""
    raw = {k: v for k, v in (raw or {}).items() if v not in (None, "")}
    out = {k: _num(raw, k, 0, default=d) for k, d in
           (("offset_um", 1000), ("length_um", 1000), ("thickness_um", 0), ("hatch_um", 50))}
    if not (out["offset_um"] > 0 and out["length_um"] > 0 and out["hatch_um"] > 0):
        raise GridError("Set the markers' Offset, Length and Hatch first: they make up each array's size")
    return out


def footprint_um(grid: dict, geo: dict) -> tuple[float, float, float, float]:
    """(u0, u1, v0, v1): what one array covers, markers included, in its own
    grid microns (cell 0,0 at 0, 0)."""
    paths = marker_paths_um(grid, geo["offset_um"], geo["length_um"], geo["thickness_um"], geo["hatch_um"])
    u0, u1, v0, v1 = _bounds(list(paths.values()))
    w, h = totals_um(grid)
    return min(u0, 0.0), max(u1, w), min(v0, 0.0), max(v1, h)


def lay_out(poly: list, raw: dict, layout: dict, geo: dict, y: float) -> list[dict]:
    """The grid `raw` describes, `count` times over inside the workspace's box,
    `spacing` apart and at least `margin` in from its edges, the group in the
    middle. Numbered as the preview draws them: the first at the left (side
    by side across) or at the top (one above the other). Returns raw grids."""
    grid = clean_grid({**raw, "origin_steps": {}})
    ups = grid["um_per_step"]
    u0, u1, v0, v1 = footprint_um(grid, geo)
    xs, zs = [q[0] for q in poly], [q[1] for q in poly]
    room = {"x": (max(xs) - min(xs)) * ups, "z": (max(zs) - min(zs)) * ups}
    n, m, s = layout["count"], layout["margin_um"], layout["spacing_um"]
    side = layout["side"] if layout["side"] != "auto" else ("x" if room["x"] >= room["z"] else "z")
    other = "z" if side == "x" else "x"
    size = {"x": u1 - u0, "z": v1 - v0}
    need = {side: n * size[side] + (n - 1) * s + 2 * m, other: size[other] + 2 * m}
    if need["x"] > room["x"] + 1e-6 or need["z"] > room["z"] + 1e-6:
        mm = lambda d: f"{d['x'] / 1000:.1f} x {d['z'] / 1000:.1f} mm"
        raise GridError(f"{n} arrays with their markers need {mm(need)} (X by Z); the workspace is "
                        f"{mm(room)}. Fewer or smaller arrays, or less margin or spacing")
    cx, cz = (min(xs) + max(xs)) / 2, (min(zs) + max(zs)) / 2
    cu, cv = (u0 + u1) / 2, (v0 + v1) / 2            # the footprint's middle, from cell 0,0
    out = []
    for i in range(n):
        # Drawn left to right is +u (dir_x * X); drawn top to bottom is +Z.
        d = (i - (n - 1) / 2) * (size[side] + s) / ups
        mx, mz = (cx + grid["dir_x"] * d, cz) if side == "x" else (cx, cz + d)
        out.append({**raw, "centered": True, "workspace_origin_steps": None,
                    "origin_steps": {"x": round(mx - grid["dir_x"] * cu / ups), "y": y,
                                     "z": round(mz - grid["dir_z"] * cv / ups)}})
    return out


def column_gaps(poly: list, grid: dict, left, right) -> tuple:
    """The gaps typed at the workspace's left and right edges (as drawn), as
    this grid's own at column 0 and at its last column: the slide is flat, so
    along a straight line. One gap: no tilt. (app.js gridDefine, for one grid.)"""
    if left is None:
        return None, None
    right = left if right is None else right
    if len(poly) < 4:
        return left, right
    us = sorted((x - grid["origin_steps"]["x"]) * grid["dir_x"] * grid["um_per_step"] for x, _ in poly)
    a, b = (us[0] + us[1]) / 2, (us[-2] + us[-1]) / 2
    if b <= a:
        return left, right
    at = lambda u: left + (right - left) * (u - a) / (b - a)
    return at(0.0), at((grid["cols"] - 1) * grid["pitch_x_um"])


# ── where a run starts and ends ─────────────────────────────────
_SIGNS = dict(zip(CORNERS, ((-1, -1), (1, -1), (-1, 1), (1, 1))))


def marker_vertex_um(grid: dict, name: str, offset_um: float) -> tuple[float, float]:
    """The inside corner of marker `name`'s L: `offset` out from its corner
    cell on both axes (see marker_paths_um)."""
    (su, sv), (w, h) = _SIGNS[name], totals_um(grid)
    return (w if su > 0 else 0.0) + su * offset_um, (h if sv > 0 else 0.0) + sv * offset_um


def nearest_marker(grid: dict, row: int, col: int, offset_um: float) -> str:
    here = cell_um(grid, row, col)
    return min(CORNERS, key=lambda n: math.dist(here, marker_vertex_um(grid, n, offset_um)))


def _seg_gap(p, a, b) -> float:
    """Distance from point p to the segment a-b."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = 0.0 if not (dx or dy) else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy)))
    return math.dist(p, (a[0] + t * dx, a[1] + t * dy))


def route_um(grid: dict, row: int, col: int, end: tuple) -> list[tuple[float, float]]:
    """A way from a cell to `end` that keeps half a pitch from every other
    cell: straight if it can, else one leg along each axis (out of the array
    first). The points after the cell, `end` last. A cell inside the array has
    no such way: an error.
    ponytail: every cell checked against every leg, O(cells); fine to 200 x 200."""
    start, clear = cell_um(grid, row, col), 0.5 * min(grid["pitch_x_um"], grid["pitch_z_um"])
    others = [cell_um(grid, r, c) for r in range(grid["rows"]) for c in range(grid["cols"])
              if (r, c) != (row, col)]
    for way in ([end], [(start[0], end[1]), end], [(end[0], start[1]), end]):
        pts = [start, *way]
        if all(_seg_gap(q, a, b) > clear - 1e-9 for a, b in zip(pts, pts[1:]) for q in others):
            return way
    raise GridError(f"{cell_key(row, col)} is inside the array: no way to a marker passes no other cell")


# ── text ────────────────────────────────────────────────────────
MAX_TEXT = 40
MAX_TEXT_POINTS = 20000
# With no Speed set, text is drawn no faster than this: a slanted line is only
# straight while both motors really run at the speeds they are given.
TEXT_STEPS_S = 1000


def clean_text(raw: dict | None) -> dict:
    """What to write and how wide the pen is; not yet what it takes to spray it."""
    raw = {k: v for k, v in (raw or {}).items() if v is not None}
    out = {"text": str(raw.get("text", "Texas")).strip(),
           "height_um": _num(raw, "height_um", default=2000),
           "thickness_um": _num(raw, "thickness_um", 0, default=0),
           "hatch_um": _num(raw, "hatch_um", default=50)}
    if not out["text"]:
        raise GridError("Type the text to spray")
    if len(out["text"]) > MAX_TEXT:
        raise GridError(f"The text is longer than {MAX_TEXT} characters")
    missing = sorted(set(out["text"]) - set(FONT))
    if missing:
        raise GridError(f"No letter for {' '.join(missing)}")
    if out["height_um"] <= 0:
        raise GridError("The text's height must be greater than 0")
    if out["thickness_um"] > out["height_um"] / 4:
        raise GridError("Too thick to read: Thickness must be under a quarter of the Height")
    if out["hatch_um"] <= 0:
        raise GridError("The hatch spacing must be greater than 0")
    if out["thickness_um"] / out["hatch_um"] > MAX_HATCH_LINES:
        raise GridError(f"The hatch is too fine: more than {MAX_HATCH_LINES} lines")
    return out


def thicken(pts: list, thickness: float, hatch: float) -> list:
    """A line made `thickness` wide: copies of it `hatch` apart, side by side
    about the original, joined end to end into one unbroken path."""
    n = int(thickness / hatch + 1e-9) + 1
    if n == 1:
        return pts
    m, closed = len(pts) - 1, pts[0] == pts[-1]
    normals = []                            # of each segment, to its left
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        length = math.hypot(bx - ax, by - ay)
        normals.append((-(by - ay) / length, (bx - ax) / length))
    shift = []                              # of each point, for 1 micron of offset
    for i in range(m + 1):
        ax, ay = normals[i - 1 if i else (m - 1 if closed else 0)]
        bx, by = normals[i if i < m else (0 if closed else m - 1)]
        # Along the corner's bisector, longer the sharper it is, up to 2.
        k = 1 / max(0.5, math.sqrt(max(0.0, (1 + ax * bx + ay * by) / 2)))
        sx, sy = ax + bx, ay + by
        length = math.hypot(sx, sy) or 1.0
        shift.append((sx / length * k, sy / length * k))
    path = []
    for j in range(n):
        d = (j - (n - 1) / 2) * hatch
        line = [(x + sx * d, y + sy * d) for (x, y), (sx, sy) in zip(pts, shift)]
        path += line[::-1] if j % 2 else line
    return path


def _bounds(paths: list) -> tuple[float, float, float, float]:
    x, y = [p[0] for path in paths for p in path], [p[1] for path in paths for p in path]
    return min(x), max(x), min(y), max(y)


def text_paths_um(s: dict) -> list:
    """The text's strokes, letter by letter, in microns about its middle (x
    right, y up). The whole of it, pen width included, is height_um high."""
    pen, strokes = 0.0, []
    for letter in s["text"]:
        width, lines = FONT[letter]
        strokes += [[(pen + x, y) for x, y in line] for line in lines]
        pen += width
    _, _, lo, hi = _bounds(strokes)
    tall = (hi - lo) or 21.0                # "-" has no height: as big as beside a capital

    def at(scale):
        return [thicken([(x * scale, y * scale) for x, y in line], s["thickness_um"], s["hatch_um"])
                for line in strokes]
    scale = (s["height_um"] - s["thickness_um"]) / tall
    paths = at(scale)
    if hi > lo:                             # what the pen's width really added
        _, _, y0, y1 = _bounds(paths)
        paths = at(scale + (s["height_um"] - (y1 - y0)) / tall)
    x0, x1, y0, y1 = _bounds(paths)
    return [[(x - (x0 + x1) / 2, y - (y0 + y1) / 2) for x, y in path] for path in paths]


# ── image: a spot pattern from slidesplitter ────────────────────
MAX_IMAGE_SPOTS = 20000
MAX_PULSES = 255
# ponytail: a guess at each spot's arrival check and command latency, not
# measured; the estimate is low by about this much per spot if it is off.
SPOT_OVERHEAD_S = 0.1


def clean_image(raw: dict | None) -> dict:
    """Spots as [x, y, pulses], microns from the image's top-left (x right, y
    down), in printing order; and how a pulse is given."""
    raw = {k: v for k, v in (raw or {}).items() if v is not None}
    spots = raw.get("spots")
    if not isinstance(spots, list) or not spots:
        raise GridError("Load a pattern file first")
    if len(spots) > MAX_IMAGE_SPOTS:
        raise GridError(f"More than {MAX_IMAGE_SPOTS} spots")
    out = []
    for p in spots:
        try:
            x, y, k = float(p[0]), float(p[1]), float(p[2])
        except (TypeError, ValueError, IndexError, KeyError):
            raise GridError("Every spot needs x, y and pulses")
        if not (math.isfinite(x) and math.isfinite(y)) or k != int(k) or not 0 <= k <= MAX_PULSES:
            raise GridError(f"A spot's pulses must be a whole number, 0 to {MAX_PULSES}")
        if k:
            out.append((x, y, int(k)))
    if not out:
        raise GridError("No spot has a pulse")
    s = {"name": str(raw.get("name") or "pattern")[:200],
         "pulse_ms": _num(raw, "pulse_ms", 0, default=0),
         "delay_ms": _num(raw, "delay_ms", 0, default=0),
         "spot_um": _num(raw, "spot_um", 0, default=0) or None,
         "width_um": _num(raw, "width_um", 0, default=0) or max(x for x, _, _ in out),
         "height_um": _num(raw, "height_um", 0, default=0) or max(y for _, y, _ in out),
         "spots": out}
    if s["pulse_ms"] <= 0:
        raise GridError("The pulse width must be greater than 0")
    return s


def image_time_s(pts: list, s: dict, settings: dict) -> float:
    """Pulses and waits, plus each move: every axis on its own trapezoid
    (triangle when too short for full speed); the slowest sets the time."""
    total = sum(p["k"] for p in pts) * (s["pulse_ms"] + s["delay_ms"]) / 1000 + len(pts) * SPOT_OVERHEAD_S
    rate = {a: (float((settings.get(a) or {}).get("speed") or 1000),
                float((settings.get(a) or {}).get("accel") or 500)) for a in "xz"}
    for p, q in zip(pts, pts[1:]):
        t = 0.0
        for a, (v, acc) in rate.items():
            d = abs(q[a] - p[a])
            t = max(t, d / v + v / acc if d >= v * v / acc else 2 * math.sqrt(d / acc))
        total += t
    return total


# ── trigger ─────────────────────────────────────────────────────
def clean_trigger(raw: dict | None) -> dict:
    raw = {k: v for k, v in (raw or {}).items() if v is not None}
    out = {"tracker": str(raw.get("tracker") or ""), "edge": raw.get("edge", "rising"),
           "delay_ms": _num(raw, "delay_ms", 0, 60_000, default=0),
           "min_gap_ms": _num(raw, "min_gap_ms", 0, 60_000, default=0),
           "keep_pumps": bool(raw.get("keep_pumps"))}
    if not out["tracker"]:
        raise GridError("Choose the tracker that triggers the move")
    if out["edge"] not in ("rising", "falling"):
        raise GridError("The trigger edge must be rising or falling")
    return out


LAST_CUT_S = 10.0   # after the last cell, how long to wait for its plug's water to close its clip


class Trigger:
    """The tracker a trigger run waits on.

    `feed` gets the gate's state for every frame, on the tracker thread; a
    change of state is handed to the event loop, where everything else here
    runs. The trigger edge ends the cell in hand. The opposite edge is when the
    plug has passed the gate: how long the stage had to get to the next cell.
    A trigger edge while the stage is not waiting in a cell (delay, script,
    travel) is a plug that went by too soon: counted as missed, not acted on."""

    def __init__(self, settings: dict, loop):
        self.s, self.loop = settings, loop
        self.state: bool | None = None          # tracker thread only
        self.fired: asyncio.Future | None = None
        self.rec: dict | None = None            # the latest trigger's times
        self.last_ns: int | None = None
        self.missed = 0
        self.recs: list[dict] = []
        # For the record: on_edge(active, t_ns) gets every edge. on_clear(tag,
        # rec, t_ns) gets the first opposite edge after each plug (the water
        # back), with the tag the trigger was armed with when that plug came.
        self.on_edge: Callable | None = None
        self.on_clear: Callable | None = None
        self.tag = self.rec_tag = None

    def feed(self, active: bool, t_s: float, seen_ns: int) -> None:
        was, self.state = self.state, bool(active)
        if was is None or was == self.state:
            return                              # the first frame is the baseline
        self.loop.call_soon_threadsafe(self.edge, self.state, int(t_s * 1e9), seen_ns)

    def edge(self, active: bool, t_ns: int, seen_ns: int) -> None:
        rec = self.rec
        if self.on_edge is not None:
            self.on_edge(active, t_ns)
        if active != (self.s["edge"] == "rising"):
            if rec is not None and rec["t_clear_ns"] is None:
                rec["t_clear_ns"] = t_ns
                self.measure(rec)
                if self.on_clear is not None and not rec.get("cut_ns"):
                    # ponytail: a flicker cuts here, not at the settled edge;
                    # every edge is in the record to cut again offline.
                    rec["cut_ns"] = t_ns
                    self.on_clear(self.rec_tag, rec, t_ns)
            return
        if self.last_ns is not None and t_ns - self.last_ns < self.s["min_gap_ms"] * 1e6:
            if rec is not None:                 # chatter: the plug has not passed yet
                rec["t_clear_ns"] = None
                self.measure(rec)
            return
        if self.fired is None or self.fired.done():
            if rec is not None:
                self.last_ns = t_ns
                self.missed += 1
                rec["missed"] += 1
            return
        self.last_ns = t_ns
        self.rec = {"t_frame_ns": t_ns, "t_seen_ns": seen_ns, "t_move_ns": None,
                    "t_arrived_ns": None, "t_clear_ns": None, "missed": 0}
        self.recs.append(self.rec)
        self.rec_tag = self.tag
        self.fired.set_result(self.rec)

    def arm(self, tag=None) -> None:
        self.fired, self.tag = self.loop.create_future(), tag

    def moved(self, t_move_ns: int, t_arrived_ns: int) -> None:
        if self.rec is not None:
            self.rec["t_move_ns"], self.rec["t_arrived_ns"] = t_move_ns, t_arrived_ns
            self.measure(self.rec)

    def measure(self, rec: dict) -> None:
        """What the times say. react: plug at the gate (the frame's capture) to
        the move order, delay included. spare: the time left when the stage
        arrived before the plug's end reached the tip; below 0, too slow."""
        t0, move, there, clear = (rec[k] for k in ("t_frame_ns", "t_move_ns", "t_arrived_ns", "t_clear_ns"))
        ms = lambda b, a: None if a is None or b is None else round((b - a) / 1e6, 1)
        rec["react_ms"], rec["travel_ms"], rec["plug_ms"] = ms(move, t0), ms(there, move), ms(clear, t0)
        spent = ms(there, t0)
        rec["spare_ms"] = (None if spent is None or rec["plug_ms"] is None
                           else round(rec["plug_ms"] + self.s["delay_ms"] - spent, 1))

    def summary(self) -> dict:
        last = next((r for r in reversed(self.recs) if r["t_arrived_ns"] is not None), None)
        spares = [r["spare_ms"] for r in self.recs if r.get("spare_ms") is not None]
        keys = ("react_ms", "travel_ms", "plug_ms", "spare_ms")
        return {"waiting": self.fired is not None and not self.fired.done(),
                "fired": len(self.recs), "missed": self.missed,
                "last": {k: last.get(k) for k in keys} if last else None,
                "worst_spare_ms": min(spares) if spares else None}


# ── grid_data.json ──────────────────────────────────────────────
def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _blank() -> dict:
    return {"kind": KIND, "version": VERSION, "grid": None, "auto_runs": [], "cells": {},
            "markers": {"settings": {}, "corners": {}}, "texts": [], "workspace": {"corners": {}},
            "arrays": None, "images": []}


# One array's own part of the data. The active array's is at the top level,
# where everything else reads it; the others' wait in arrays["parked"].
PARKED = ("grid", "cells", "markers")


class GridStore:
    """The workspace folder's grid_data.json, held in memory and rewritten whole
    (atomically) on every change. `rev` lets the UI refetch only when needed."""

    def __init__(self, log: Callable[[str], None] = lambda msg: None):
        self.folder: Path | None = None
        self.data: dict = _blank()
        self.rev = 0
        self._log = log
        self.text = json.dumps(self.data)   # as last written: what /data serves, no re-encode
        self.deferred = False   # during an auto run, writes wait for the next travel

    def touch(self) -> None:
        """A change to save: now, or, during an auto run, at the next travel.
        Writing is ~7 ms per 140 kB of JSON on the event loop; inside a cell
        that lengthened the waits, and between cells it was dead time."""
        if self.deferred:
            self._dirty = True
        else:
            self.save()

    def flush(self) -> None:
        if getattr(self, "_dirty", False):
            self.save()

    @property
    def grid(self) -> dict | None:
        return self.data["grid"]

    def load(self, folder: str) -> dict:
        text = str(folder or "").strip().strip('"')
        if not text:
            raise GridError("Choose the recording Folder first: grid_data.json is kept there")
        path = Path(text).expanduser()
        target = path / FILE
        data = _blank()
        if target.is_file():
            try:
                data = json.loads(target.read_text())
            except (OSError, ValueError) as exc:
                raise GridError(f"Cannot read {target}: {exc}")
            if not isinstance(data, dict) or data.get("kind") != KIND:
                raise GridError(f"{target} is not an Array-wise grid file")
            for key, value in _blank().items():
                data.setdefault(key, value)
            data["workspace"]["corners"] = complete_corners(data["workspace"]["corners"])
        self.folder, self.data = path, data
        self.text = json.dumps(data, indent=1)
        self.rev += 1
        return data

    def save(self) -> None:
        """A failed write is logged, not fatal: the run matters more than its log."""
        self.rev += 1
        self._dirty = False
        self.text = json.dumps(self.data, indent=1)
        if self.folder is None:
            return
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            target = self.folder / FILE
            tmp = target.with_name(target.name + ".tmp")
            tmp.write_text(self.text)
            os.replace(tmp, target)
        except OSError as exc:
            self._log(f"Could not write {FILE}: {exc}")

    def used(self) -> list[str]:
        return [k for k, c in self.data["cells"].items() if c.get("runs")]

    def define(self, raw: dict, confirm: bool = False, center_y: float | None = None) -> dict:
        """Set the grid. With `center_y`, in the middle of the workspace (if one
        is marked) at that Y, unless that would only move cells that already
        have runs or markers: then it stays where it is. A change that would orphan recorded cells needs
        `confirm`; the old file is then kept as grid_data_<stamp>.json and a
        new grid starts."""
        if self.folder is None:
            raise GridError("Choose the recording Folder first")
        if self.data.get("arrays"):
            raise GridError("Arrays are laid out: change them with Lay out arrays, or Reset grid first")
        old, markers = self.grid, self.data["markers"]
        sprayed = any(m.get("done") for m in markers["corners"].values())
        orphans = lambda g: destructive(old, g, self.used()) or (
            sprayed and any(old[k] != g[k] for k in _SHAPE))
        poly = workspace_polygon(self.data["workspace"]["corners"])
        if center_y is not None and poly:
            stay = {**raw, "origin_steps": (old or {}).get("origin_steps"), "centered": False,
                    "workspace_origin_steps": (old or {}).get("workspace_origin_steps")}
            in_use = old is not None and bool(sprayed or self.used())
            raw = stay if in_use and not orphans(clean_grid(stay)) else center_in(poly, raw, center_y)
        grid = clean_grid(raw)
        if orphans(grid):
            if not confirm:
                raise GridError("NEEDS_CONFIRM: this moves cells that already have runs or markers. "
                                "The current grid_data.json will be archived and a new grid started.")
            target = self.folder / FILE
            if target.is_file():
                os.replace(target, self.folder / f"grid_data_{_stamp()}.json")
            self.data = {**_blank(), "workspace": self.data["workspace"]}
        elif sprayed and (old["rows"], old["cols"]) != (grid["rows"], grid["cols"]):
            # The grid grew: the sprayed brackets mark the OLD corners. Keep the
            # record, and let the new corners start pending.
            markers.setdefault("history", []).append(
                {"rows": old["rows"], "cols": old["cols"], "settings": markers["settings"],
                 "corners": markers["corners"]})
            markers["corners"] = {}
        self.data["grid"] = grid
        self.save()
        return grid

    def reset(self) -> str | None:
        """Start over with no grid. A file holding runs or markers is kept as
        grid_data_<stamp>.json first; returns that name, or None."""
        if self.folder is None:
            raise GridError("Choose the recording Folder first")
        kept = None
        target = self.folder / FILE
        recorded = self.recorded() or self.data["auto_runs"] or self.data["texts"] or self.data["images"]
        if recorded and target.is_file():
            kept = f"grid_data_{_stamp()}.json"
            os.replace(target, self.folder / kept)
        # The workspace is where the slide is, not the grid: it stays.
        self.data = {**_blank(), "workspace": self.data["workspace"]}
        self.save()
        return kept

    # ── several arrays ──────────────────────────────────────────
    def n_arrays(self) -> int:
        a = self.data.get("arrays")
        return len(a["parked"]) if a else 0

    def array_view(self, k: int) -> dict:
        """Array k's grid, cells and markers, wherever they are kept."""
        a = self.data.get("arrays")
        if not a or k == a["active"]:
            return {key: self.data[key] for key in PARKED}
        return a["parked"][k]

    def recorded(self) -> bool:
        """Does any array have a run or a marker?"""
        return any(any(c.get("runs") for c in v["cells"].values()) or v["markers"]["corners"]
                   for v in map(self.array_view, range(self.n_arrays() or 1)))

    def select_array(self, k) -> None:
        """Make array k the one everything works on."""
        a = self.data.get("arrays")
        if not a:
            raise GridError("No arrays are laid out")
        if not isinstance(k, int) or isinstance(k, bool) or not 0 <= k < len(a["parked"]):
            raise GridError(f"There is no array {k}")
        if k != a["active"]:
            a["parked"][a["active"]] = {key: self.data[key] for key in PARKED}
            self.data.update(a["parked"][k])
            a["parked"][k], a["active"] = None, k
            self.save()

    def make_arrays(self, raw: dict, layout: dict, geo: dict, y: float,
                    gaps: tuple = (None, None), confirm: bool = False) -> None:
        """Lay out `count` arrays of the grid `raw` describes in the workspace
        (see lay_out), at this Y, the first one active. Doing it again where
        any has runs or markers needs `confirm`: the file is then kept as
        grid_data_<stamp>.json and everything starts over."""
        if self.folder is None:
            raise GridError("Choose the recording Folder first")
        poly = workspace_polygon(self.data["workspace"]["corners"])
        if not poly:
            raise GridError("Mark the workspace first (two opposite corners will do): the arrays go inside it")
        layout, geo = clean_layout(layout), marker_geometry(geo)
        grids = []
        for g in lay_out(poly, raw, layout, geo, y):
            g["gap_left_um"], g["gap_right_um"] = column_gaps(poly, clean_grid(g), *gaps)
            g["edge_gaps_um"] = list(gaps) if gaps[0] is not None else None
            grids.append(clean_grid(g))
        keep = {"workspace": self.data["workspace"]}
        if self.recorded():
            if not confirm:
                raise GridError("NEEDS_CONFIRM: cells or markers already have runs. The current "
                                "grid_data.json will be archived and new arrays started.")
            target = self.folder / FILE
            if target.is_file():
                os.replace(target, self.folder / f"grid_data_{_stamp()}.json")
        else:
            keep.update(texts=self.data["texts"], auto_runs=self.data["auto_runs"])
        fresh = lambda g: {"grid": g, "cells": {}, "markers": {"settings": {}, "corners": {}}}
        self.data = {**_blank(), **keep, **fresh(grids[0]),
                     "arrays": {"layout": layout, "markers": geo, "active": 0,
                                "parked": [None] + [fresh(g) for g in grids[1:]]}}
        self.save()

    def set_workspace(self, corner: str | None, position: dict | None) -> None:
        """Mark one corner at `position`; no corner clears them all."""
        if self.folder is None:
            raise GridError("Choose the recording Folder first")
        if corner is None:
            self.data["workspace"] = {"corners": {}}
        elif corner not in WORKSPACE_CORNERS:
            raise GridError(f"Bad corner {corner!r}")
        else:
            self.data["workspace"]["corners"][corner] = {a: float(position[a]) for a in ("x", "z")}
            self.data["workspace"]["corners"] = complete_corners(self.data["workspace"]["corners"])
        self.save()

    def outside(self, points) -> bool:
        """Any of these {x, z} steps outside the marked workspace?"""
        poly = workspace_polygon(self.data["workspace"]["corners"])
        return any(not in_workspace(poly, q["x"], q["z"]) for q in points)

    def cell(self, row: int, col: int) -> dict:
        grid = self.grid
        u, v = cell_um(grid, row, col)
        return self.data["cells"].setdefault(
            cell_key(row, col), {"row": row, "col": col, "x_um": u, "z_um": v, "runs": []})

    def is_done(self, key: str) -> bool:
        cell = self.data["cells"].get(key) or {}
        return any(r.get("status") == "done" for r in cell.get("runs", []))


# ── the runner ──────────────────────────────────────────────────
@dataclass
class GridHooks:
    """Everything the runner touches outside itself.

    run_script(body, on_step)  awaitable; on_step(name, value, t_ns) per command
    stop_script()              stops the script running now
    command(cmd)               one hardware command ({"move_abs": {...}}), now
    position()                 {"x","y","z"} in steps (reported, or commanded
                               when there is no stage)
    has_stage()                False: moves are desired-state only, arrival is instant
    stage_settings()           {"x": {"speed", "accel", ...}, ...}
    pump_setpoints()           [mBar, ...] per channel
    stage_stop()               halt motion where it is (never a re-zero)
    recording_folder()         the normal recording's session folder, or None
    clips(run_dir, request)    -> a clip recorder, or None when unavailable:
                               arm() awaitable, open(key, on_done) -> info dict,
                               close(), finish() awaitable
    tracker_problem(name)      why that tracker cannot trigger, or None
    mark_trigger(t_s)          start pred_wait's clock at this perf_counter time
    """
    run_script: Callable[[list, Callable], Awaitable[None]]
    stop_script: Callable[[], None]
    command: Callable[[dict], Any]
    position: Callable[[], dict]
    has_stage: Callable[[], bool]
    stage_settings: Callable[[], dict]
    pump_setpoints: Callable[[], list]
    stage_stop: Callable[[], None]
    recording_folder: Callable[[], str | None] = lambda: None
    clips: Callable[[Path, dict], Any] | None = None
    tracker_problem: Callable[[str], str | None] = lambda name: None
    mark_trigger: Callable[[float], None] = lambda t_s: None
    perf_ns: Callable[[], int] = time.perf_counter_ns
    wall: Callable[[], float] = time.time
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    log: Callable[[str], None] = lambda msg: None


class GridRunner:
    """One asyncio task at a time: a move, a manual run, an automatic run, or
    the markers. Stop (and any failure) zeroes every pump channel and halts the
    stage where it is."""

    def __init__(self, store: GridStore, hooks: GridHooks):
        self.store, self.h = store, hooks
        self._task: asyncio.Task | None = None
        self.job: str | None = None
        self.cell: str | None = None       # the cell (or marker corner) in hand
        self.done = self.total = 0
        self.error = ""
        self._steps: list | None = None    # the timeline being written
        self._clips = None
        self._manual_run: str | None = None     # run id shared by a manual session
        self._manual_clips = None
        self._trigger: Trigger | None = None    # only while a trigger run goes
        self.trigger_info: dict | None = None   # the last one's numbers
        self._keep_pumps = False                # Stop leaves the pumps as they are
        self._slice: dict | None = None         # a trigger run's cut recording

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def recording_clips(self) -> bool:
        """An automatic split run is in progress (between cells included)."""
        return self._clips is not None

    def status(self) -> dict:
        return {"busy": self.busy, "job": self.job if self.busy else None, "cell": self.cell,
                "done": self.done, "total": self.total, "error": self.error,
                "folder": str(self.store.folder) if self.store.folder else None,
                "trigger": self._trigger.summary() if self._trigger else self.trigger_info,
                "array": (self.store.data.get("arrays") or {}).get("active"), "rev": self.store.rev,
                "image_resume": None if self.busy else self.image_resume()}

    def on_tracker(self, results) -> None:
        """Every frame's tracker results, on the TRACKER thread."""
        trig = self._trigger
        if trig is None:
            return
        seen = self.h.perf_ns()
        for r in results:
            if r.tracker_name == trig.s["tracker"]:
                trig.feed(r.active, r.timestamp, seen)

    # ── plumbing ────────────────────────────────────────────────
    def _need_grid(self) -> dict:
        if self.store.grid is None:
            raise GridError("Define the grid first")
        return self.store.grid

    def _start(self, job: str, coro) -> None:
        if self.busy:
            coro.close()
            raise GridError("BUSY: another Array-wise job is running; stop it first")
        self.job, self.error, self.done, self.total = job, "", 0, 0
        self._keep_pumps = False
        self._task = asyncio.get_running_loop().create_task(self._guard(coro))

    async def _guard(self, coro) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception as exc:           # a script error, a stage that never arrived
            self.error = str(exc) if isinstance(exc, GridError) else f"{type(exc).__name__}: {exc}"
            self.h.log(f"Stopped: {self.error}")
            self._safe_state()
        finally:
            self._steps = None

    def _safe_state(self, keep_pumps: bool = False) -> None:
        """Pumps to zero first, so spraying ends; then the stage stops where it
        is. Nothing is re-zeroed and nothing moves. `keep_pumps`: the operator
        asked for Stop to leave the flow running (a trigger run); a failure
        still zeroes them."""
        self.h.stop_script()
        for i, _ in enumerate([] if keep_pumps else self.h.pump_setpoints()):
            self._do({"set_pressure": {"channel": i + 1, "pressure": 0}}, source="stop")
        self.h.stage_stop()
        for clips in (self._clips, self._manual_clips):
            if clips is not None:
                clips.close()
        self.store.save()

    async def stop(self) -> None:
        task = self._task
        if task is None or task.done():
            return
        # Safe state BEFORE the cancel: the pumps are zeroed at once, and the
        # zero rows land in the timeline the cancelled job is about to save.
        self._safe_state(self._keep_pumps)
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        self.h.log("Stopped")

    def _spawn(self, coro) -> None:
        """Run to completion in the background (clip encodes outlive their job)."""
        task = asyncio.get_running_loop().create_task(coro)
        self._bg = getattr(self, "_bg", set())
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    def on_command(self, event: dict) -> None:
        """Bus handler: marks the step just logged with whether the hardware
        took the order."""
        steps = self._steps
        if not steps or "hardware_sent" not in event:
            return
        last = steps[-1]
        if "sent" not in last and last["cmd"].replace("zero_pressure", "set_pressure") == event.get("name"):
            last["sent"] = bool(event["hardware_sent"])

    def _log_step(self, name: str, value: dict, t_ns: int, source: str | None = None) -> None:
        if self._steps is None:
            return
        row = step_row(name, value, t_ns)
        if source:
            row["source"] = source
        self._steps.append(row)

    def _do(self, cmd: dict, source: str = "auto") -> None:
        """A hardware command of the runner's own, logged like a script's."""
        name, value = validate_command(cmd)
        self._log_step(name, value, self.h.perf_ns(), source)
        self.h.command(cmd)

    async def _wait(self, ms: float, source: str = "auto") -> None:
        if ms > 0:
            self._log_step("wait", {"ms": ms}, self.h.perf_ns(), source)
            await self.h.sleep(ms / 1000.0)


    async def _move_to(self, target: dict, log: bool = False) -> None:
        """Move every axis at once and wait until the stage reports it is there.
        (Y used to wait for X and Z when it was coming closer; the operator
        wants them together, always.) The stage is on its way once the commands
        are out: that is when a deferred grid_data.json write costs nothing."""
        start = self.h.position()
        for axis in ("y", "x", "z"):
            if axis in target:
                cmd = {"move_abs": {"axis": axis, "distance": target[axis]}}
                self._do(cmd) if log else self.h.command(cmd)
        self.store.flush()
        if not self.h.has_stage():
            return                          # desired state only: nothing to wait for
        settings = self.h.stage_settings()
        dist = max(abs(target[a] - start[a]) for a in target)
        speed = min(float((settings.get(a) or {}).get("speed") or 1000) for a in target)
        deadline = self.h.clock() + 3.0 * dist / max(speed, 1.0) + 5.0
        hits = 0
        while True:
            pos = self.h.position()
            near = all(abs(pos[a] - target[a]) <= ARRIVE_TOL_STEPS for a in target)
            hits = hits + 1 if near else 0
            if hits >= 2:
                return
            if self.h.clock() > deadline:
                raise GridError(f"The stage did not arrive (target {target}, now {pos})")
            await self.h.sleep(POLL_S)

    def _cell_rc(self, key: str) -> tuple[int, int]:
        row, col = parse_key(key)
        if not in_grid(self._need_grid(), row, col):
            raise GridError(f"{key} is outside the grid")
        return row, col

    def _free(self) -> None:
        if self.busy:
            raise GridError("BUSY: another Array-wise job is running; stop it first")

    def _new_run(self, mode, run_id, script, body, values, target) -> dict:
        return {"run_id": run_id, "mode": mode, "script": script, "script_body": body,
                "vars": values, "status": "running", "started": _now_iso(),
                # perf_counter restarts with the server: this pair turns t_ns
                # into a clock time, for this run only.
                "clock": {"perf_counter_ns": self.h.perf_ns(), "unix_time": self.h.wall()},
                "t_start_ns": None, "t_end_ns": None, "target_steps": target,
                "position_steps": None, "steps": [], "clip": None,
                "recording": self.h.recording_folder()}

    async def _cell(self, run: dict, row: int, col: int, body: list, clips,
                    settle: float = 0.0, after: float = 0.0, trig: "Trigger | None" = None,
                    save: bool = True) -> None:
        """Open the clip, settle, (wait for the trigger,) run the script, wait,
        close the clip. The run is recorded however it ends. Nothing here waits
        on an encoder."""
        key = cell_key(row, col)
        if save:
            self.store.cell(row, col)["runs"].append(run)
        self._steps = run["steps"]
        run["position_steps"] = self.h.position()
        opened = False
        try:
            if clips is not None:
                if not clips.ready:         # only ever true if arming fell behind
                    await clips.arm()
                meta = {k: run[k] for k in ("vars", "y_um", "field_kv_cm", "kv", "lhs_point", "replicate")
                        if k in run}
                run.update(clips.open(key, lambda info, run=run: (run.update(info), self.store.touch()),
                                      meta))
                run["t_clip_open_ns"] = self.h.perf_ns()
                opened = True
            run["t_start_ns"] = self.h.perf_ns()
            await self._wait(settle)
            if trig is not None:
                await self._await_trigger(trig, run)
            if body or trig is None:
                await self.h.run_script(body, self._log_step)
            await self._wait(after)
            run["status"] = "done"
        except asyncio.CancelledError:
            run["status"] = "stopped"
            raise
        except Exception as exc:
            run["status"], run["error"] = "error", str(exc)
            raise
        finally:
            run["t_end_ns"] = self.h.perf_ns()
            if opened:
                clips.close()
                run["t_clip_close_ns"] = self.h.perf_ns()
            if save:
                self.store.touch()

    async def _await_trigger(self, trig: "Trigger", run: dict | None) -> dict:
        """Wait for the plug, then for the delay, counted from the frame that
        showed it (so the pipeline's own latency is inside it, not on top).
        No run: at the start point, before the first cell."""
        while not trig.fired.done():
            await asyncio.wait([trig.fired], timeout=0.5)
            why = None if trig.fired.done() else self.h.tracker_problem(trig.s["tracker"])
            if why:
                raise GridError(why)
        rec = trig.fired.result()
        self._log_step("trigger", trig.s, rec["t_frame_ns"], "auto")
        left = rec["t_frame_ns"] / 1e9 + trig.s["delay_ms"] / 1e3 - self.h.perf_ns() / 1e9
        if left > 0:
            await self.h.sleep(left)
        if run is not None:
            run["trigger"] = rec
            if run["script_body"]:
                self.h.mark_trigger(rec["t_frame_ns"] / 1e9)
        return rec

    def _make_clips(self, run_id: str, record: dict):
        clips = self.h.clips(self.store.folder / run_id, record) if self.h.clips else None
        if clips is None:
            raise GridError("Split recording is not available")
        return clips

    # ── move, manual ────────────────────────────────────────────
    def start_move(self, key: str, y_um: float | None = None) -> None:
        """To a cell. With `y_um` (the Y automatic mode has planned there), Y
        goes where a run would put it."""
        self._free()
        row, col = self._cell_rc(key)
        # X and Z; by hand, the distance (Y) is the operator's. With a tilt set,
        # Y moves only by the tilt's change from where the stage is now, so the
        # gap the operator set is kept.
        grid = self.store.grid
        target = cell_steps(grid, row, col)
        if y_um is not None:
            y = _num({"Y": y_um}, "Y")
            target["y"] = round(grid["origin_steps"]["y"] + (y + cell_tilt_um(grid, col)) / grid["um_per_step"])
        elif grid.get("gap_right_um") is not None and self.h.has_stage():
            pos = self.h.position()
            u_now = (pos["x"] - grid["origin_steps"]["x"]) * grid["dir_x"] * grid["um_per_step"]
            dy = cell_tilt_um(grid, col) - tilt_um(grid, u_now)
            target["y"] = round(pos["y"] + dy / grid["um_per_step"])

        async def job():
            self.cell = key
            await self._move_to(target)
        self._start("move", job())

    def start_manual(self, key: str, name: str, body: list, *, split: bool = False,
                     record: dict | None = None, confirm_rerun: bool = False, save: bool = True) -> None:
        self._free()
        row, col = self._cell_rc(key)
        names = script_vars(body)
        if names:
            raise GridError(f"'{name}' uses variables ({', '.join(names)}); use automatic mode")
        if save and self.store.is_done(key) and not confirm_rerun:
            raise GridError(f"NEEDS_CONFIRM: {key} already has a run")
        target = cell_steps(self.store.grid, row, col)
        pos = self.h.position()
        off = max(abs(pos[a] - target[a]) for a in ("x", "z"))
        if off > AT_CELL_TOL_STEPS:
            raise GridError(f"The stage is {off:g} steps from {key}; Move to it first")

        async def job():
            self.cell, self.total = key, 1
            clips = await self._manual_session(split and save, record or {})
            grid = self.store.grid
            tilt = cell_tilt_um(grid, col)
            bound = tilt_body(body, tilt, grid["um_per_step"])
            run = self._new_run("manual", self._manual_run, name, bound, script_npv(body), target)
            run["tilt_um"] = tilt
            await self._cell(run, row, col, bound, clips, save=save)
            self.done = 1
        self._start("manual", job())

    async def _manual_session(self, split: bool, record: dict):
        """Manual runs share one run id (and, split, one folder of clips) until
        an automatic run, a folder change, or split being switched off."""
        if not split:
            await self.end_manual_session()
            self._manual_run = self._manual_run or f"run_{_stamp()}_manual"
            return None
        if self._manual_clips is None:
            self._manual_run = f"run_{_stamp()}_manual"
            self._manual_clips = self._make_clips(self._manual_run, record)
            await self._manual_clips.arm()
        return self._manual_clips

    async def end_manual_session(self) -> None:
        clips, self._manual_clips = self._manual_clips, None
        if clips is not None:
            self._manual_run = None
            self._spawn(clips.finish())


    # ── automatic ───────────────────────────────────────────────
    def _ramps(self, req: dict, body: list) -> tuple[dict, dict]:
        given = req.get("vars") or {}
        ramps = {}
        for name in script_vars(body):
            if name not in given:
                raise GridError(f"Set a value for variable {name}")
            ramps[name] = clean_ramp(given[name], name)
        return ramps, clean_ramp(req.get("y_um"), "y_um")

    def _design(self, req: dict, body: list):
        """(cells to visit, at(row, col) -> (vars, y_um, extra), record): the
        per-cell values of a ramp (`design` "ramp", the default) or of a Latin
        hypercube ("lhs"); `record` is what the auto_runs entry keeps of it.
        "trigger" is a ramp whose cells each wait for a tracker. With `field`
        ({kv}), the Y values are kV/cm and each cell's Y is worked out."""
        field = clean_field(req.get("field"), self._need_grid())
        keys = [cell_key(*self._cell_rc(k)) for k in (req.get("cells") or [])]
        npv = {"non_programmable_variables": script_npv(body)}
        if req.get("design") == "lhs":
            lhs = clean_lhs(req.get("lhs"), script_vars(body))
            # Counts and channels must be whole; so are stage steps (the stage
            # rounds them anyway, and the record should say what it did).
            whole = {k for k, u in var_units(body).items() if u in ("int", "steps")}
            d = lhs_design(keys, lhs, whole)
            npv["field"] = field
            if field:                       # sampled evenly in kV/cm, not in distance
                lhs["field_kv_cm"] = lhs.pop("y_um")
                d["varied"] = ["field_kv_cm" if v == "y_um" else v for v in d["varied"]]
                for pt in d["points"]:
                    pt["field_kv_cm"] = pt["y_um"]
                    pt["y_um"] = field_y_um(field, pt["field_kv_cm"])

            def at(row, col):
                hit = d["assign"].get(cell_key(row, col))
                if hit is None:
                    raise GridError(f"{cell_key(row, col)} is not in the LHS design")
                pt = d["points"][hit[0]]
                extra = {"field_kv_cm": pt["field_kv_cm"], "kv": field["kv"]} if field else {}
                return pt["vars"], pt["y_um"], {"lhs_point": hit[0], "replicate": hit[1], **extra}
            return list(d["assign"]), at, {"design": "lhs", "lhs": {**lhs, **d}, **npv}
        ramps, y_um = self._ramps(req, body)

        def at(row, col):
            y, extra = ramp_value(y_um, row, col), {}
            if field:
                try:
                    y, extra = field_y_um(field, y), {"field_kv_cm": y, "kv": field["kv"]}
                except GridError as exc:
                    raise GridError(f"{cell_key(row, col)}: {exc}")
            return {n: ramp_value(r, row, col) for n, r in ramps.items()}, y, extra
        record = {"design": "ramp", "vars": ramps, "y_um": None if field else y_um,
                  "field": {**field, "ramp": y_um} if field else None, **npv}
        if req.get("design") == "trigger":
            record.update(design="trigger", trigger=clean_trigger(req.get("trigger")))
        return keys, at, record

    def lhs(self, req: dict, body: list) -> dict:
        """The design Start would run, for the preview (and its seed)."""
        self._need_grid()
        _, _, record = self._design({**req, "design": "lhs"}, body)
        return record["lhs"]

    def plan(self, req: dict, body: list) -> dict:
        """What one cell WILL get, from the same code that will run it."""
        row, col = self._cell_rc(req.get("cell"))
        _, at, record = self._design(req, body)
        values, y, extra = at(row, col)
        first = [step_row("trigger", record["trigger"])] if "trigger" in record else []
        p = bind_cell(self.store.grid, body, values, y, row, col)
        return {"cell": cell_key(row, col), "vars": p["vars"], "y_um": p["y_um"],
                "tilt_um": p["tilt_um"], **extra,
                "target_steps": p["target_steps"], "steps": first + flatten(p["body"])}

    def _auto_plan(self, req: dict, body: list):
        """(selected keys, [(row, col, bound cell)] in visiting order, record,
        order). The whole plan is built, and so validated, before anything moves."""
        grid = self._need_grid()
        keys = [cell_key(*self._cell_rc(k)) for k in (req.get("cells") or [])]
        if not keys:
            raise GridError("Select at least one cell")
        cells, at, record = self._design(req, body)
        raw_order = req.get("order") or {}
        order = {"first": "cols" if raw_order.get("first") == "cols" else "rows",
                 "serpentine": bool(raw_order.get("serpentine", True))}
        plan = []
        for r, c in order_cells(cells, **order):
            values, y, extra = at(r, c)
            plan.append((r, c, {**bind_cell(grid, body, values, y, r, c), "extra": extra}))
        return keys, plan, record, order

    def _dumps(self, req: dict, plan: list) -> dict:
        """Where a run starts and ends: the inside corner of the marker nearest
        its first cell, and of the one nearest its last, at those cells' Y.
        `via`: the points between the start and the first cell, and between
        the last cell and the end, so the way passes no other cell. The
        markers' Offset is the sprayed one, else the one in the form."""
        grid = self.store.grid
        offset = (self.store.data["markers"].get("settings") or {}).get("offset_um") \
            or marker_geometry(req.get("markers"))["offset_um"]
        ups, o = grid["um_per_step"], grid["origin_steps"]
        out = {}
        for which, (r, c, p) in (("start", plan[0]), ("end", plan[-1])):
            name = nearest_marker(grid, r, c, offset)
            end = marker_vertex_um(grid, name, offset)
            way = route_um(grid, r, c, end)
            target = to_steps(grid, *end)
            target["y"] = round(o["y"] + (p["y_um"] + tilt_um(grid, end[0])) / ups)
            via = [to_steps(grid, *q) for q in way[:-1]]
            out[which] = {"corner": name, "cell": cell_key(r, c), "target_steps": target,
                          "via": via[::-1] if which == "start" else via}
        return out

    def plan_dumps(self, req: dict, body: list) -> dict:
        """What start_auto with `dumps` would use, for the preview. A trigger
        run's cells are a ramp's: no tracker needed to know where they are."""
        if req.get("design") == "trigger":
            req = {**req, "design": "ramp"}
        return self._dumps(req, self._auto_plan(req, body)[1])

    def start_move_dump(self, req: dict, body: list, which: str) -> None:
        """Straight to the start (or end) point of the run `req` describes."""
        self._free()
        if which not in ("start", "end"):
            raise GridError("which must be start or end")
        d = self.plan_dumps(req, body)[which]

        async def job():
            self.cell = f"{which}_{d['corner']}"
            await self._move_to(d["target_steps"])
        self._start("move", job())

    def start_auto(self, req: dict, body: list) -> str:
        self._free()
        keys, plan, record, order = self._auto_plan(req, body)
        trigger = record.get("trigger")
        if trigger:
            why = self.h.tracker_problem(trigger["tracker"])
            if why:
                raise GridError(why)
        # A trigger run's timing is the trigger and its delay, nothing else.
        waits = clean_waits({} if trigger else req.get("waits_ms"))
        stage = {k: _num(req.get("stage") or {}, k, 1) for k in ("speed", "accel")
                 if (req.get("stage") or {}).get(k) not in (None, "")}
        dumps = self._dumps(req, plan) if req.get("dumps") else None
        save = req.get("save") is not False     # False: a test run, nothing kept of it
        done = sum(self.store.is_done(k) for k in set(keys)) if save else 0
        out = sum(self.store.outside([p["target_steps"]]) for _, _, p in plan)
        ask = ([f"{done} selected cell(s) already have a run"] if done else []) + (
            [f"{out} cell(s) are outside the workspace"] if out else [])
        if dumps and self.store.outside([d["target_steps"] for d in dumps.values()]):
            ask.append("the start or end point is outside the workspace")
        if ask and not req.get("confirm_rerun"):
            raise GridError("NEEDS_CONFIRM: " + "; ".join(ask))
        array = self.store.data["arrays"]["active"] if self.store.n_arrays() else None
        entry = {"id": f"run_{_stamp()}_auto" + ("" if array is None else f"_a{array + 1}"),
                 "array": array, "dumps": dumps, "started": _now_iso(), "status": "running",
                 "script": str(req.get("script") or ""), "script_body": body, **record,
                 "order": order, "waits_ms": waits, "stage": stage,
                 "split_recording": bool(req.get("split")) and save,
                 "cells": [cell_key(r, c) for r, c, _ in plan], "error": ""}
        if save:
            self.store.data["auto_runs"].append(entry)
            self.store.save()
        self._start("auto", self._job_auto(entry, plan, waits, stage, req.get("record") or {}, save))
        self._keep_pumps = bool(trigger and trigger["keep_pumps"])
        return entry["id"]

    async def _job_auto(self, entry: dict, plan: list, waits: dict, stage: dict, record: dict,
                        save: bool = True) -> None:
        self.total = len(plan)
        await self.end_manual_session()
        self._manual_run = None
        saved = {a: dict(self.h.stage_settings().get(a) or {}) for a in "xyz"}
        clips = trig = None
        self.store.deferred = True          # writes go into travel, not into cells
        try:
            if stage:
                for axis in "xyz":
                    self.h.command({"set_stage": {"axis": axis, **stage}})
            if entry["split_recording"]:
                clips = self._clips = self._make_clips(entry["id"], record)
                await clips.arm()               # before the first move, not at a cell
            if entry.get("trigger"):
                trig = self._trigger = Trigger(entry["trigger"], asyncio.get_running_loop())
                edges = entry["trigger_edges"] = []     # [frame perf_counter_ns, 1 active / 0 not]
                trig.on_edge = lambda active, t_ns: self._note_edge(edges, active, t_ns)
            # A trigger run's clips are one recording, cut where the water comes
            # back after each plug: a cell's clip holds its drop and then the oil
            # that ends it. Every other run: a clip per cell, as it always was.
            sliced = entry["sliced_recording"] = trig is not None and clips is not None
            if sliced:
                self._slice = {"clips": clips, "open": None, "late": None, "closed": asyncio.Event()}
                trig.on_clear = self._cut
            runs = []
            for row, col, p in plan:
                run = self._new_run("auto", entry["id"], entry["script"], p["body"],
                                    p["vars"], p["target_steps"])
                run["y_um"], run["tilt_um"] = p["y_um"], p["tilt_um"]
                run.update(p["extra"])
                runs.append((cell_key(row, col), run))
            dumps, via = entry.get("dumps"), []
            if dumps and trig is not None:
                # The flow is tuned at the start point; its next plug sends the
                # stage to the first cell, as a cell's plug sends it to the next.
                start = dumps["start"]
                self.cell = f"start_{start['corner']}"
                await self._move_to(start["target_steps"])   # no time after Go to start
                trig.arm(runs[0])
                start["trigger"] = await self._await_trigger(trig, None)
                via = start["via"]
            for i, (row, col, p) in enumerate(plan):
                key, run = runs[i]
                self.cell = key
                nxt = plan[i + 1][:2] if i + 1 < len(plan) else None
                run["t_move_ns"] = self.h.perf_ns()
                for q in via if i == 0 else ():
                    await self._move_to(q)
                await self._move_to(p["target_steps"])      # the only variable gap
                run["t_arrived_ns"] = self.h.perf_ns()
                if sliced and i == 0 and not dumps:
                    self._open_clip(runs[0], None)          # no plug before it to cut at
                if trig is not None:
                    trig.moved(run["t_move_ns"], run["t_arrived_ns"])
                    trig.arm(runs[i + 1] if i + 1 < len(runs) else None)
                await self._cell(run, row, col, p["body"], None if sliced else clips, waits["settle"],
                                 wait_after(waits, (row, col), nxt), trig, save)
                self.done = i + 1
            if dumps:                                       # the rest of the flow goes on a marker
                end, t0 = dumps["end"], self.h.perf_ns()
                self.cell = f"end_{end['corner']}"
                for q in [*end["via"], end["target_steps"]]:
                    await self._move_to(q)
                if trig is not None:
                    trig.moved(t0, self.h.perf_ns())
            if sliced and not self._slice["closed"].is_set():
                try:                                        # the last clip ends with its plug's water
                    await asyncio.wait_for(self._slice["closed"].wait(), LAST_CUT_S)
                except asyncio.TimeoutError:
                    entry["last_cut"] = "timeout"
                    clips.close({"end": f"no edge within {LAST_CUT_S:g} s"})
            entry["status"] = "done"
        except asyncio.CancelledError:
            entry["status"] = "stopped"
            raise
        except Exception as exc:
            entry["status"], entry["error"] = "error", str(exc)
            raise
        finally:
            entry["ended"] = _now_iso()
            self._slice = None
            if trig is not None:
                self._trigger = None
                self.trigger_info = entry["trigger_stats"] = {**trig.summary(), "waiting": False}
            self.store.deferred = False
            if stage:
                for axis, was in saved.items():
                    back = {k: was[k] for k in ("speed", "accel") if was.get(k)}
                    if back:
                        self.h.command({"set_stage": {"axis": axis, **back}})
            self.store.save()
            if clips is not None:
                self._clips = None
                self._spawn(clips.finish())     # encodes outlive the run

    # ── a trigger run's one recording, cut per cell ─────────────
    def _note_edge(self, edges: list, active: bool, t_ns: int) -> None:
        """Every gate edge, into grid_data.json and the open clip's events,
        with the time of the frame that showed it (data_frames.csv's
        perf_counter_ns), so any cut can be made again from the files."""
        edges.append([t_ns, int(active)])
        if self._clips is not None:
            self._clips.note({"type": "trigger_edge", "tracker": self._trigger.s["tracker"],
                              "active": bool(active), "frame_perf_ns": t_ns})

    def _cut(self, tagged, rec: dict, t_ns: int) -> None:
        """The water is back after a plug: the clip of the cell that plug ended
        closes and the next cell's opens, on the same frame. `tagged` is that
        next cell, (key, run); None after the last one."""
        sl = self._slice
        if sl is None:
            return
        end = {"end_edge_frame_ns": t_ns, "plug_frame_ns": rec["t_frame_ns"]}
        if sl["open"] is not None:
            sl["open"][1]["clip_end_edge_ns"] = t_ns
        if tagged is None:
            sl["clips"].close(end if sl["open"] else None)
            sl["open"] = sl["late"] = None
            sl["closed"].set()
        else:
            self._open_clip(tagged, t_ns, end)
        self.store.touch()

    def _open_clip(self, tagged, t_ns: int | None, end: dict | None = None) -> None:
        """Open the clip of `tagged` = (key, run), handing over from the one open."""
        sl = self._slice
        key, run = tagged
        if not sl["clips"].ready:           # arming fell behind: the open one records on
            sl["late"] = (tagged, t_ns, end)
            self._spawn(self._open_late(sl))
            return
        meta = {k: run[k] for k in ("vars", "y_um", "field_kv_cm", "kv", "lhs_point", "replicate")
                if k in run}
        meta["start_edge_frame_ns"] = t_ns
        run.update(sl["clips"].open(key, lambda info, run=run: (run.update(info), self.store.touch()),
                                    meta, end))
        run["t_clip_open_ns"], run["clip_start_edge_ns"] = self.h.perf_ns(), t_ns
        sl["open"] = tagged

    async def _open_late(self, sl: dict) -> None:
        try:
            await sl["clips"].arm()
        except Exception as exc:
            self.h.log(f"Clip: {exc}")
            return
        if self._slice is sl and sl["late"] is not None:
            (tagged, t_ns, end), sl["late"] = sl["late"], None
            if t_ns is not None:
                tagged[1]["clip_late_ms"] = round((self.h.perf_ns() - t_ns) / 1e6, 1)
            self._open_clip(tagged, t_ns, end)

    # ── alignment markers ───────────────────────────────────────
    def start_markers(self, req: dict) -> None:
        self._free()
        grid = self._need_grid()
        settings = clean_markers(req.get("settings"))
        recorded = self.store.data["markers"]["corners"]
        asked = [c for c in (req.get("corners") or []) if c in CORNERS]
        if asked:
            ask = ["that marker is already sprayed"] if any(
                recorded.get(c, {}).get("done") for c in asked) else []
        else:
            asked, ask = None, []
        # With arrays, Spray markers does every array's that are not yet
        # sprayed; one picked by hand is the active array's alone.
        n = self.store.n_arrays()
        here = self.store.data["arrays"]["active"] if n else 0
        plan = []
        for k in ([here] if asked or not n else range(n)):
            view = self.store.array_view(k)
            corners = asked or [c for c in CORNERS if not view["markers"]["corners"].get(c, {}).get("done")]
            paths = self._marker_paths(view["grid"], settings)
            out = [c.upper() for c in corners if self.store.outside(paths[c])]
            if out:
                ask.append(f"marker {', '.join(out)}{f' of array {k + 1}' if n else ''} is outside the workspace")
            if corners:
                plan.append((k, corners))
        if not plan:
            raise GridError("Every marker is already sprayed")
        geo = (self.store.data.get("arrays") or {}).get("markers")
        if geo and any(abs(geo[k] - settings[k]) > 1e-6 for k in ("offset_um", "length_um", "thickness_um")):
            ask.append("the arrays were laid out for other marker sizes (Lay out arrays again to fit these)")
        if ask and not req.get("confirm_rerun"):
            raise GridError("NEEDS_CONFIRM: " + "; ".join(ask))
        self._start("markers", self._job_markers_all(plan, settings))

    async def _job_markers_all(self, plan: list, s: dict) -> None:
        """Each array's in turn, that one active while it sprays; the one active
        before is active again after."""
        self.total = sum(len(c) for _, c in plan)
        n = self.store.n_arrays()
        back = self.store.data["arrays"]["active"] if n else None
        try:
            for k, corners in plan:
                if n:
                    self.store.select_array(k)
                self.store.data["markers"]["settings"] = s
                await self._job_markers(self.store.grid, s, corners, self.done)
        finally:
            if n:
                self.store.select_array(back)

    @staticmethod
    def _marker_paths(grid: dict, s: dict) -> dict:
        """Each corner's path in stage steps."""
        return {name: [to_steps(grid, u, v) for u, v in pts] for name, pts in marker_paths_um(
            grid, s["offset_um"], s["length_um"], s["thickness_um"], s["hatch_um"]).items()}

    async def _job_markers(self, grid: dict, s: dict, corners: list, done_before: int = 0) -> None:
        paths = self._marker_paths(grid, s)
        y = round(grid["origin_steps"]["y"] + s["y_um"] / grid["um_per_step"])
        recorded = self.store.data["markers"]["corners"]
        for i, name in enumerate(corners):
            self.cell = f"marker_{name}"
            path = paths[name]
            u0 = (path[0]["x"] - grid["origin_steps"]["x"]) * grid["dir_x"] * grid["um_per_step"]
            y_here = y + round(tilt_um(grid, u0) / grid["um_per_step"])
            rec = {"done": False, "status": "running", "started": _now_iso(),
                   "clock": {"perf_counter_ns": self.h.perf_ns(), "unix_time": self.h.wall()},
                   "path_steps": path, "steps": [],
                   "t_start_ns": self.h.perf_ns(), "t_end_ns": None}
            if recorded.get(name, {}).get("done"):
                rec["previous"] = [*recorded[name].pop("previous", []), recorded[name]]
            recorded[name] = rec
            self._steps = rec["steps"]
            try:
                await self._spray(path, y_here, s, grid["um_per_step"])
                rec["done"], rec["status"] = True, "done"
            except asyncio.CancelledError:
                rec["status"] = "stopped"
                raise
            except Exception as exc:
                rec["status"], rec["error"] = "error", str(exc)
                raise
            finally:
                rec["t_end_ns"] = self.h.perf_ns()
                self.store.save()
            self.done = done_before + i + 1

    async def _spray(self, path: list, y: float, s: dict, ups: float, straight: bool = False) -> None:
        """To the start of a path (stage steps) at this Y, then along it with
        the pump on: one continuous line. Slow only while spraying; the trip
        there is at stage speed, pressure untouched.

        `straight`: the two motors each run at their own speed, so a move that
        is neither along an axis nor at 45 degrees would bend where the shorter
        one finishes. Their speeds and accelerations are shared out for each
        move so both arrive together."""
        await self._move_to({**path[0], "y": y}, log=True)
        was = {a: {k: v for k, v in (self.h.stage_settings().get(a) or {}).items()
                   if k in ("speed", "accel") and v} for a in "xz"}
        speed = None if s["speed_um_s"] is None else max(1, round(s["speed_um_s"] / ups))
        if straight and speed is None:
            speed = min([TEXT_STEPS_S, *(w["speed"] for w in was.values() if "speed" in w)])
        accel = min((w["accel"] for w in was.values() if "accel" in w), default=500)
        now: dict = {}

        def set_axis(axis, **values):
            if now.get(axis) != values:
                now[axis] = values
                self.h.command({"set_stage": {"axis": axis, **values}})
        channel = s["channel"]
        try:
            if speed and not straight:
                for a in "xz":
                    set_axis(a, speed=speed)
            before = ([*self.h.pump_setpoints()] + [0.0] * channel)[channel - 1]
            self._do({"set_pressure": {"channel": channel, "pressure": s["pressure"]}})
            for here, point in zip(path, path[1:]):
                if straight:
                    d = {a: abs(point[a] - here[a]) for a in "xz"}
                    length = math.hypot(d["x"], d["z"])
                    for a in "xz":
                        if d[a]:
                            set_axis(a, speed=max(1, round(speed * d[a] / length)),
                                     accel=max(1, round(accel * d[a] / length)))
                await self._move_to(point, log=True)
            self._do({"set_pressure": {"channel": channel, "pressure": before}})
        finally:
            for a in now:
                back = {k: was[a][k] for k in now[a] if k in was[a]}
                if back:
                    self.h.command({"set_stage": {"axis": a, **back}})

    # ── text ────────────────────────────────────────────────────
    def _text(self, req: dict, ups: float) -> tuple[dict, list]:
        """The text's settings, and its strokes in stage steps: in the middle of
        the workspace, to be read on the sprayed side (seen from the emitter, a
        spot further right is +X and one higher up is -Z)."""
        poly = workspace_polygon(self.store.data["workspace"]["corners"])
        if not poly:
            raise GridError("Mark the workspace's corners first: the text goes in its middle")
        s = clean_text(req)
        cx, cz = middle(poly)
        paths = []
        for path in text_paths_um(s):
            pts = [{"x": round(cx + u / ups), "z": round(cz - v / ups)} for u, v in path]
            pts = pts[:1] + [q for p, q in zip(pts, pts[1:]) if q != p]
            paths.append(pts)
        if sum(map(len, paths)) > MAX_TEXT_POINTS:
            raise GridError("Too many lines: use a wider Hatch or a shorter text")
        return s, paths

    def _text_ups(self, ups: float) -> float:
        return self.store.grid["um_per_step"] if self.store.grid else ups

    def plan_text(self, req: dict, ups: float) -> dict:
        """What start_text would draw, for the preview."""
        ups = self._text_ups(ups)
        s, paths = self._text(req, ups)
        flat = [q for path in paths for q in path]
        size = lambda a: (max(q[a] for q in flat) - min(q[a] for q in flat)) * ups
        return {"paths": [[[q["x"], q["z"]] for q in path] for path in paths],
                "width_um": size("x"), "height_um": size("z"), "outside": self.store.outside(flat),
                "length_um": sum(math.hypot(q["x"] - p["x"], q["z"] - p["z"])
                                 for path in paths for p, q in zip(path, path[1:])) * ups}

    def start_text(self, req: dict, ups: float) -> None:
        self._free()
        if self.store.folder is None:
            raise GridError("Choose the recording Folder first")
        ups, grid = self._text_ups(ups), self.store.grid
        s, paths = self._text(req, ups)
        # The markers' own spray settings; where a marker goes is no concern here.
        spray = clean_markers({**(req.get("settings") or {}), **s, "offset_um": 1, "length_um": 1})
        s.update({k: spray[k] for k in ("channel", "pressure", "y_um", "speed_um_s")})
        flat = [q for path in paths for q in path]
        ask = ["it runs outside the workspace"] if self.store.outside(flat) else []
        if any(k["done"] for rec in self.store.data["texts"] for k in rec["strokes"]):
            ask.append("a text is already sprayed here")
        if grid:
            low, high = ({a: f(q[a] for q in flat) for a in "xz"} for f in (min, max))
            spots = [cell_steps(grid, *parse_key(k)) for k in self.store.used()]
            n = sum(all(low[a] <= q[a] <= high[a] for a in "xz") for q in spots)
            if n:
                ask.append(f"{n} cell(s) under it already have runs")
        if ask and not req.get("confirm_rerun"):
            raise GridError("NEEDS_CONFIRM: " + "; ".join(ask))
        # Y as for a marker: from the origin's. With no grid, from where it is now.
        y = (grid["origin_steps"] if grid else self.h.position())["y"] + s["y_um"] / ups
        self._start("text", self._job_text(grid, s, paths, y, ups))

    async def _job_text(self, grid: dict | None, s: dict, paths: list, y: float, ups: float) -> None:
        """Each stroke like a marker: there with the pump as it is, pump on,
        along it, pump back."""
        self.total = len(paths)
        rec = {"text": s["text"], "settings": s, "status": "running", "started": _now_iso(),
               "clock": {"perf_counter_ns": self.h.perf_ns(), "unix_time": self.h.wall()},
               "strokes": [{"path_steps": path, "done": False} for path in paths],
               "steps": [], "t_start_ns": self.h.perf_ns(), "t_end_ns": None}
        self.store.data["texts"].append(rec)
        self._steps = rec["steps"]
        self.store.save()
        try:
            for i, path in enumerate(paths):
                self.cell = f"text_{i}"
                tilt = tilt_um(grid, (path[0]["x"] - grid["origin_steps"]["x"]) * grid["dir_x"] * ups) if grid else 0
                await self._spray(path, round(y + tilt / ups), s, ups, straight=True)
                rec["strokes"][i]["done"] = True
                self.done = i + 1
                self.store.save()
            rec["status"] = "done"
        except asyncio.CancelledError:
            rec["status"] = "stopped"
            raise
        except Exception as exc:
            rec["status"], rec["error"] = "error", str(exc)
            raise
        finally:
            rec["t_end_ns"] = self.h.perf_ns()
            self.store.save()



    # ── image ───────────────────────────────────────────────────
    def _image(self, req: dict, ups: float) -> tuple[dict, list]:
        """The pattern's settings, and its spots in stage steps: the image's box
        in the middle of the workspace, the right way round on the sprayed side
        (as text: right is +X, down is +Z)."""
        poly = workspace_polygon(self.store.data["workspace"]["corners"])
        if not poly:
            raise GridError("Mark the workspace's corners first: the image goes in its middle")
        s = clean_image(req)
        cx, cz = middle(poly)
        w, h = s["width_um"] / 2, s["height_um"] / 2
        pts = [{"x": round(cx + (u - w) / ups), "z": round(cz + (v - h) / ups), "k": k}
               for u, v, k in s.pop("spots")]
        return s, pts

    def plan_image(self, req: dict, ups: float) -> dict:
        """Where start_image would spray, and about how long it takes."""
        ups = self._text_ups(ups)
        s, pts = self._image(req, ups)
        return {"spots": [[p["x"], p["z"], p["k"]] for p in pts], "outside": self.store.outside(pts),
                "pulses": sum(p["k"] for p in pts), "time_s": image_time_s(pts, s, self.h.stage_settings()),
                "tilt": bool(self.store.grid and self.store.grid.get("gap_right_um") is not None)}

    def start_image(self, req: dict, ups: float) -> None:
        self._free()
        if self.store.folder is None:
            raise GridError("Choose the recording Folder first")
        ups, grid = self._text_ups(ups), self.store.grid
        if req.get("resume"):               # the last stopped spray, from the spot it was on
            rec = self.image_resume(full=True)
            if rec is None:
                raise GridError("No stopped image to resume")
            pts = [{"x": x, "z": z, "k": k} for x, z, k in rec["spots"]]
            y = rec.get("y_steps", (grid["origin_steps"] if grid else self.h.position())["y"]
                        + rec["settings"]["y_um"] / ups)
            self._start("image", self._job_image(grid, rec["settings"], pts, y, ups, rec))
            return
        s, pts = self._image(req, ups)
        spray = clean_markers({**(req.get("settings") or {}), "offset_um": 1, "length_um": 1})
        s.update({k: spray[k] for k in ("channel", "pressure", "y_um")})
        ask = ["it runs outside the workspace"] if self.store.outside(pts) else []
        if any(rec["done"] for rec in self.store.data["images"]):
            ask.append("an image is already sprayed here")
        if grid:
            low, high = ({a: f(q[a] for q in pts) for a in "xz"} for f in (min, max))
            spots = [cell_steps(grid, *parse_key(k)) for k in self.store.used()]
            n = sum(all(low[a] <= q[a] <= high[a] for a in "xz") for q in spots)
            if n:
                ask.append(f"{n} cell(s) under it already have runs")
        if ask and not req.get("confirm_rerun"):
            raise GridError("NEEDS_CONFIRM: " + "; ".join(ask))
        y = (grid["origin_steps"] if grid else self.h.position())["y"] + s["y_um"] / ups
        self._start("image", self._job_image(grid, s, pts, y, ups))

    def image_resume(self, full: bool = False):
        """The last image spray if it stopped part way (Stop or an error), else None."""
        rec = (self.store.data.get("images") or [None])[-1]
        if not rec or rec["status"] not in ("stopped", "error") or rec["done"] >= len(rec["spots"]):
            return None
        return rec if full else {"name": rec["name"], "done": rec["done"], "spots": len(rec["spots"])}

    async def _job_image(self, grid: dict | None, s: dict, pts: list, y: float, ups: float,
                         rec: dict | None = None) -> None:
        """To each spot (Y with the slide's tilt), then its pulses: pump to
        Pressure for the pulse width, back to its previous setpoint, wait.
        With `rec`, carries on that stopped spray from its spot `done`: the one
        it was on gets all its pulses again."""
        self.total = len(pts)
        if rec is None:
            rec = {"name": s["name"], "settings": s, "status": "running", "started": _now_iso(),
                   "clock": {"perf_counter_ns": self.h.perf_ns(), "unix_time": self.h.wall()},
                   "spots": [[p["x"], p["z"], p["k"]] for p in pts], "done": 0, "y_steps": y,
                   "pulses_ns": [], "t_start_ns": self.h.perf_ns(), "t_end_ns": None}
            self.store.data["images"].append(rec)
        else:
            rec.setdefault("resumes", []).append({"done": rec["done"], "t_ns": self.h.perf_ns(), "at": _now_iso(),
                                                  "previous": rec["status"]})
            rec["status"] = "running"
            rec.pop("error", None)
        start = self.done = rec["done"]
        self.store.save()
        channel = s["channel"]
        before = ([*self.h.pump_setpoints()] + [0.0] * channel)[channel - 1]
        on = {"set_pressure": {"channel": channel, "pressure": s["pressure"]}}
        off = {"set_pressure": {"channel": channel, "pressure": before}}
        try:
            for i, p in enumerate(pts):
                if i < start:
                    continue
                self.cell = f"spot_{i}"
                tilt = tilt_um(grid, (p["x"] - grid["origin_steps"]["x"]) * grid["dir_x"] * ups) if grid else 0
                await self._move_to({"x": p["x"], "z": p["z"], "y": round(y + tilt / ups)})
                for _ in range(p["k"]):
                    t_on = self.h.perf_ns()
                    self._do(on)
                    await self.h.sleep(s["pulse_ms"] / 1000)
                    self._do(off)
                    rec["pulses_ns"].append([i, t_on, self.h.perf_ns()])
                    await self.h.sleep(s["delay_ms"] / 1000)
                rec["done"] = self.done = i + 1
                if i % 25 == 24:            # ponytail: the file is rewritten whole; every spot would be MBs a second
                    self.store.save()
            rec["status"] = "done"
        except asyncio.CancelledError:
            rec["status"] = "stopped"
            raise
        except Exception as exc:
            rec["status"], rec["error"] = "error", str(exc)
            raise
        finally:
            rec["t_end_ns"] = self.h.perf_ns()
            self.store.save()
