"""Array-wise (hybrid): a grid of cells on the slide, a script run in each.

The grid lies in the stage's X-Z plane (X across, Z up and down). Y is the
slide-to-emitter distance and is a parameter, never a grid axis. The origin is
soft: the stage position stored when Set origin was pressed, added to every
cell. The firmware zero is never touched.

Three jobs, one at a time: a script in one cell by hand (manual), a script
across a selection with per-cell variable values (automatic), and the four
corner alignment markers. Everything that happens in a cell is appended to
`grid_data.json` in the workspace folder, with perf_counter_ns times.

Everything outside the logic (running a script, moving, the clock, the clip
recorder) is injected, so it is testable with fakes.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..commands import (CommandError, bind_vars, script_npv, script_vars, strip_npv,
                        validate_command, var_units)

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
    if (grid["gap_left_um"] is None) != (grid["gap_right_um"] is None):
        raise GridError("Set both gaps (column 0 and the last column), or neither")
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
def clean_markers(raw: dict | None) -> dict:
    raw = raw or {}
    out = {"offset_um": _num(raw, "offset_um", default=500),
           "length_um": _num(raw, "length_um", default=1000),
           "channel": _num(raw, "channel", 1, default=1, integer=True),
           "pressure": _num(raw, "pressure", 0, default=0),
           "y_um": _num(raw, "y_um", default=0)}
    if out["offset_um"] <= 0:
        raise GridError("offset_um must be greater than 0 (the legs would run through the outer cells)")
    if out["length_um"] <= 0:
        raise GridError("length_um must be greater than 0")
    if out["pressure"] <= 0:
        # It was allowed, and on the rig a 0 left the marker Pressure field at
        # its default: the pump clicked to 0 mBar at every corner, nothing sprayed.
        raise GridError("Set the markers' Pressure (mBar): at 0 nothing sprays")
    return out


def triangle_corner(grid: dict) -> str:
    """The corner the preview draws top-left: the first column, and the top row.
    Rows follow the stage (-Z moves it down, so later rows are higher up), so
    that is the first row for +Z and the last row for -Z."""
    return "a" if grid["dir_z"] > 0 else "c"


def marker_paths_um(grid: dict, offset_um: float, length_um: float) -> dict:
    """Each corner's L, in grid microns: [far end of leg A, corner, far end of
    leg B]. The corner sits `offset` outside the box of cell centres on both
    axes; the legs run back along the box edges, so the L opens toward the grid.
    The top-left one is closed into a triangle: it says which way round to hold
    the slide."""
    width, height = totals_um(grid)
    paths = {}
    for name, (su, sv) in zip(CORNERS, ((-1, -1), (1, -1), (-1, 1), (1, 1))):
        u = (width if su > 0 else 0.0) + su * offset_um
        v = (height if sv > 0 else 0.0) + sv * offset_um
        paths[name] = [(u - su * length_um, v), (u, v), (u, v - sv * length_um)]
    closed = paths[triangle_corner(grid)]
    closed.append(closed[0])
    return paths


# ── grid_data.json ──────────────────────────────────────────────
def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _blank() -> dict:
    return {"kind": KIND, "version": VERSION, "grid": None, "auto_runs": [], "cells": {},
            "markers": {"settings": {}, "corners": {}}}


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

    def define(self, raw: dict, confirm: bool = False) -> dict:
        """Set the grid. A change that would orphan recorded cells needs
        `confirm`; the old file is then kept as grid_data_<stamp>.json and a
        new grid starts."""
        if self.folder is None:
            raise GridError("Choose the recording Folder first")
        grid = clean_grid(raw)
        old, markers = self.grid, self.data["markers"]
        sprayed = any(m.get("done") for m in markers["corners"].values())
        if destructive(old, grid, self.used()) or (
                sprayed and any(old[k] != grid[k] for k in _SHAPE)):
            if not confirm:
                raise GridError("NEEDS_CONFIRM: this moves cells that already have runs or markers. "
                                "The current grid_data.json will be archived and a new grid started.")
            target = self.folder / FILE
            if target.is_file():
                os.replace(target, self.folder / f"grid_data_{_stamp()}.json")
            self.data = _blank()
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
        recorded = self.used() or self.data["auto_runs"] or self.data["markers"]["corners"]
        if recorded and target.is_file():
            kept = f"grid_data_{_stamp()}.json"
            os.replace(target, self.folder / kept)
        self.data = _blank()
        self.save()
        return kept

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
                "rev": self.store.rev}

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

    def _safe_state(self) -> None:
        """Pumps to zero first, so spraying ends; then the stage stops where it
        is. Nothing is re-zeroed and nothing moves."""
        self.h.stop_script()
        for i, _ in enumerate(self.h.pump_setpoints()):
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
        self._safe_state()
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
        """Move and wait until the stage reports it is there. -Y is closer to
        the emitter: a Y move closer waits for X and Z to arrive, since it is
        quick and they are not, and sent together it would close the gap over
        the cell the stage is leaving (on a tilted slide, the nearer side).
        A Y move away goes first, with X and Z."""
        start = self.h.position()
        if "y" in target and len(target) > 1 and target["y"] < start["y"]:
            await self._go({a: v for a, v in target.items() if a != "y"}, start, log)
            await self._go({"y": target["y"]}, self.h.position(), log)
        else:
            await self._go(target, start, log)

    async def _go(self, target: dict, start: dict, log: bool) -> None:
        """Send the moves, Y first, and wait for arrival. The stage is on its
        way once the commands are out: that is when a deferred grid_data.json
        write costs nothing (travel time)."""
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
                    settle: float = 0.0, after: float = 0.0) -> None:
        """Open the clip, settle, run the script, wait, close the clip. The run
        is recorded however it ends. Nothing here waits on an encoder."""
        key = cell_key(row, col)
        self.store.cell(row, col)["runs"].append(run)
        self._steps = run["steps"]
        run["position_steps"] = self.h.position()
        opened = False
        try:
            if clips is not None:
                if not clips.ready:         # only ever true if arming fell behind
                    await clips.arm()
                meta = {k: run[k] for k in ("vars", "y_um", "lhs_point", "replicate") if k in run}
                run.update(clips.open(key, lambda info, run=run: (run.update(info), self.store.touch()),
                                      meta))
                run["t_clip_open_ns"] = self.h.perf_ns()
                opened = True
            run["t_start_ns"] = self.h.perf_ns()
            await self._wait(settle)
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
            self.store.touch()

    def _make_clips(self, run_id: str, record: dict):
        clips = self.h.clips(self.store.folder / run_id, record) if self.h.clips else None
        if clips is None:
            raise GridError("Split recording is not available")
        return clips

    # ── move, manual ────────────────────────────────────────────
    def start_move(self, key: str) -> None:
        self._free()
        row, col = self._cell_rc(key)
        # X and Z; by hand, the distance (Y) is the operator's. With a tilt set,
        # Y moves only by the tilt's change from where the stage is now, so the
        # gap the operator set is kept.
        grid = self.store.grid
        target = cell_steps(grid, row, col)
        if grid.get("gap_left_um") is not None and self.h.has_stage():
            pos = self.h.position()
            u_now = (pos["x"] - grid["origin_steps"]["x"]) * grid["dir_x"] * grid["um_per_step"]
            dy = cell_tilt_um(grid, col) - tilt_um(grid, u_now)
            target["y"] = round(pos["y"] + dy / grid["um_per_step"])

        async def job():
            self.cell = key
            await self._move_to(target)
        self._start("move", job())

    def start_manual(self, key: str, name: str, body: list, *, split: bool = False,
                     record: dict | None = None, confirm_rerun: bool = False) -> None:
        self._free()
        row, col = self._cell_rc(key)
        names = script_vars(body)
        if names:
            raise GridError(f"'{name}' uses variables ({', '.join(names)}); use automatic mode")
        if self.store.is_done(key) and not confirm_rerun:
            raise GridError(f"NEEDS_CONFIRM: {key} already has a run")
        target = cell_steps(self.store.grid, row, col)
        pos = self.h.position()
        off = max(abs(pos[a] - target[a]) for a in ("x", "z"))
        if off > AT_CELL_TOL_STEPS:
            raise GridError(f"The stage is {off:g} steps from {key}; Move to it first")

        async def job():
            self.cell, self.total = key, 1
            clips = await self._manual_session(split, record or {})
            grid = self.store.grid
            tilt = cell_tilt_um(grid, col)
            bound = tilt_body(body, tilt, grid["um_per_step"])
            run = self._new_run("manual", self._manual_run, name, bound, script_npv(body), target)
            run["tilt_um"] = tilt
            await self._cell(run, row, col, bound, clips)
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
        hypercube ("lhs"); `record` is what the auto_runs entry keeps of it."""
        keys = [cell_key(*self._cell_rc(k)) for k in (req.get("cells") or [])]
        npv = {"non_programmable_variables": script_npv(body)}
        if req.get("design") == "lhs":
            lhs = clean_lhs(req.get("lhs"), script_vars(body))
            # Counts and channels must be whole; so are stage steps (the stage
            # rounds them anyway, and the record should say what it did).
            whole = {k for k, u in var_units(body).items() if u in ("int", "steps")}
            d = lhs_design(keys, lhs, whole)

            def at(row, col):
                hit = d["assign"].get(cell_key(row, col))
                if hit is None:
                    raise GridError(f"{cell_key(row, col)} is not in the LHS design")
                pt = d["points"][hit[0]]
                return pt["vars"], pt["y_um"], {"lhs_point": hit[0], "replicate": hit[1]}
            return list(d["assign"]), at, {"design": "lhs", "lhs": {**lhs, **d}, **npv}
        ramps, y_um = self._ramps(req, body)

        def at(row, col):
            return ({n: ramp_value(r, row, col) for n, r in ramps.items()},
                    ramp_value(y_um, row, col), {})
        return keys, at, {"design": "ramp", "vars": ramps, "y_um": y_um, **npv}

    def lhs(self, req: dict, body: list) -> dict:
        """The design Start would run, for the preview (and its seed)."""
        self._need_grid()
        _, _, record = self._design({**req, "design": "lhs"}, body)
        return record["lhs"]

    def plan(self, req: dict, body: list) -> dict:
        """What one cell WILL get, from the same code that will run it."""
        row, col = self._cell_rc(req.get("cell"))
        _, at, _ = self._design(req, body)
        values, y, extra = at(row, col)
        p = bind_cell(self.store.grid, body, values, y, row, col)
        return {"cell": cell_key(row, col), "vars": p["vars"], "y_um": p["y_um"],
                "tilt_um": p["tilt_um"], **extra,
                "target_steps": p["target_steps"], "steps": flatten(p["body"])}

    def start_auto(self, req: dict, body: list) -> str:
        self._free()
        grid = self._need_grid()
        keys = [cell_key(*self._cell_rc(k)) for k in (req.get("cells") or [])]
        if not keys:
            raise GridError("Select at least one cell")
        done = [k for k in keys if self.store.is_done(k)]
        if done and not req.get("confirm_rerun"):
            raise GridError(f"NEEDS_CONFIRM: {len(done)} selected cell(s) already have a run")
        cells, at, record = self._design(req, body)
        waits = clean_waits(req.get("waits_ms"))
        raw_order = req.get("order") or {}
        order = {"first": "cols" if raw_order.get("first") == "cols" else "rows",
                 "serpentine": bool(raw_order.get("serpentine", True))}
        stage = {k: _num(req.get("stage") or {}, k, 1) for k in ("speed", "accel")
                 if (req.get("stage") or {}).get(k) not in (None, "")}
        # The whole plan is built (and so validated) before anything moves.
        plan = []
        for r, c in order_cells(cells, **order):
            values, y, extra = at(r, c)
            plan.append((r, c, {**bind_cell(grid, body, values, y, r, c), "extra": extra}))
        entry = {"id": f"run_{_stamp()}_auto", "started": _now_iso(), "status": "running",
                 "script": str(req.get("script") or ""), "script_body": body, **record,
                 "order": order, "waits_ms": waits, "stage": stage,
                 "split_recording": bool(req.get("split")),
                 "cells": [cell_key(r, c) for r, c, _ in plan], "error": ""}
        self.store.data["auto_runs"].append(entry)
        self.store.save()
        self._start("auto", self._job_auto(entry, plan, waits, stage, req.get("record") or {}))
        return entry["id"]

    async def _job_auto(self, entry: dict, plan: list, waits: dict, stage: dict, record: dict) -> None:
        self.total = len(plan)
        await self.end_manual_session()
        self._manual_run = None
        saved = {a: dict(self.h.stage_settings().get(a) or {}) for a in "xyz"}
        clips = None
        self.store.deferred = True          # writes go into travel, not into cells
        try:
            if stage:
                for axis in "xyz":
                    self.h.command({"set_stage": {"axis": axis, **stage}})
            if entry["split_recording"]:
                clips = self._clips = self._make_clips(entry["id"], record)
                await clips.arm()               # before the first move, not at a cell
            for i, (row, col, p) in enumerate(plan):
                self.cell = cell_key(row, col)
                nxt = plan[i + 1][:2] if i + 1 < len(plan) else None
                run = self._new_run("auto", entry["id"], entry["script"], p["body"],
                                    p["vars"], p["target_steps"])
                run["y_um"], run["tilt_um"] = p["y_um"], p["tilt_um"]
                run.update(p["extra"])
                run["t_move_ns"] = self.h.perf_ns()
                await self._move_to(p["target_steps"])      # the only variable gap
                run["t_arrived_ns"] = self.h.perf_ns()
                await self._cell(run, row, col, p["body"], clips, waits["settle"],
                                 wait_after(waits, (row, col), nxt))
                self.done = i + 1
            entry["status"] = "done"
        except asyncio.CancelledError:
            entry["status"] = "stopped"
            raise
        except Exception as exc:
            entry["status"], entry["error"] = "error", str(exc)
            raise
        finally:
            entry["ended"] = _now_iso()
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

    # ── alignment markers ───────────────────────────────────────
    def start_markers(self, req: dict) -> None:
        self._free()
        grid = self._need_grid()
        settings = clean_markers(req.get("settings"))
        recorded = self.store.data["markers"]["corners"]
        asked = [c for c in (req.get("corners") or []) if c in CORNERS]
        if asked:
            if any(recorded.get(c, {}).get("done") for c in asked) and not req.get("confirm_rerun"):
                raise GridError("NEEDS_CONFIRM: that marker is already sprayed")
        else:
            asked = [c for c in CORNERS if not recorded.get(c, {}).get("done")]
            if not asked:
                raise GridError("Every marker is already sprayed")
        self.store.data["markers"]["settings"] = settings
        self._start("markers", self._job_markers(grid, settings, asked))

    async def _job_markers(self, grid: dict, s: dict, corners: list) -> None:
        self.total = len(corners)
        paths = marker_paths_um(grid, s["offset_um"], s["length_um"])
        y = round(grid["origin_steps"]["y"] + s["y_um"] / grid["um_per_step"])
        recorded = self.store.data["markers"]["corners"]
        for i, name in enumerate(corners):
            self.cell = f"marker_{name}"
            path = [to_steps(grid, u, v) for u, v in paths[name]]
            y_here = y + round(tilt_um(grid, paths[name][0][0]) / grid["um_per_step"])
            rec = {"done": False, "status": "running", "started": _now_iso(),
                   "clock": {"perf_counter_ns": self.h.perf_ns(), "unix_time": self.h.wall()},
                   "path_steps": path, "steps": [],
                   "t_start_ns": self.h.perf_ns(), "t_end_ns": None}
            if recorded.get(name, {}).get("done"):
                rec["previous"] = [*recorded[name].pop("previous", []), recorded[name]]
            recorded[name] = rec
            self._steps = rec["steps"]
            try:
                await self._move_to({**path[0], "y": y_here}, log=True)    # pressure untouched
                channel = s["channel"]
                before = ([*self.h.pump_setpoints()] + [0.0] * channel)[channel - 1]
                self._do({"set_pressure": {"channel": channel, "pressure": s["pressure"]}})
                for point in path[1:]:                                # one continuous line
                    await self._move_to(point, log=True)
                self._do({"set_pressure": {"channel": channel, "pressure": before}})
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
            self.done = i + 1

