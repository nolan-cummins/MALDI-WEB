"""On-Demand Deposition (manual): the loop and the saved config.

The operator deposits alternating water and oil droplets onto a slide by hand,
using five scripts (push water, push oil, generate droplet, move stage to the
water spot, move stage to the oil spot). This module adds the optional loop
that chains them, so the scheme can be tested before it is automated.

One cycle, phase-invariant (the phase is read from the tip, never assumed):

    CHECK     read the tip (debounced): S0 = what is at the emitter now
    GENERATE  run the Generate-droplet script, settle, read droplet size/volume
    PUSH      while the tip still reads S0: run Push-water, settle, re-read
    MOVE      S0 water -> Move-stage (oil);  S0 oil -> Move-stage (water)

Push-water is the line straight to the emitter, so it pushes whatever is there
out, oil or water. Push-oil is manual only.

Everything outside the cycle (running a script, reading a tracker, the clock)
is injected, so the cycle is testable with fakes.
"""
from __future__ import annotations

import asyncio
import csv
import json
import os
import time
from datetime import datetime
from collections import deque
from pathlib import Path
from typing import Awaitable, Callable

KIND = "on_demand_deposition"
VERSION = 1

SLOTS = ("push_water", "push_oil", "generate", "move_water", "move_oil")
TIP_WATER, TIP_OIL = "water", "oil"
STAGES = ("check", "generate", "push", "move")

# Name -> (default, minimum, maximum). Milliseconds and seconds as named.
LIMITS = {
    "debounce_ms": (100.0, 0.0, 5000.0),
    "settle_generate_ms": (500.0, 0.0, 600000.0),
    "settle_push_ms": (300.0, 0.0, 600000.0),
    "max_pushes": (10, 1, 1000),
    "timeout_s": (60.0, 1.0, 3600.0),
}
HISTORY_LEN = 50
POLL_S = 0.01
RESULTS_JSON = "deposition_results.json"
RESULTS_CSV = "deposition_results.csv"


class DepositionError(ValueError):
    pass


def tip_label(active: bool, invert: bool) -> str:
    """Light is water and dark is oil; `invert` swaps them. `active` already
    includes the tracker's own inverted flag."""
    water = bool(active) != bool(invert)
    return TIP_WATER if water else TIP_OIL


def clean_settings(raw: dict | None) -> dict:
    """Validate and normalise everything the one-off holds. Unknown keys are
    dropped; bad numbers are an error rather than silently clamped."""
    raw = raw or {}
    scripts_in = raw.get("scripts") or {}
    trackers_in = raw.get("trackers") or {}
    out = {
        "scripts": {s: str(scripts_in.get(s) or "").strip() for s in SLOTS},
        "trackers": {"droplet": str(trackers_in.get("droplet") or "").strip(),
                     "tip": str(trackers_in.get("tip") or "").strip()},
        "invert": bool(raw.get("invert", False)),
    }
    for key, (default, lo, hi) in LIMITS.items():
        value = raw.get(key, default)
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise DepositionError(f"{key} must be a number")
        if not lo <= value <= hi:
            raise DepositionError(f"{key} must be between {lo:g} and {hi:g}")
        out[key] = int(value) if key == "max_pushes" else value
    return out


def build_config(settings: dict) -> dict:
    return {"kind": KIND, "version": VERSION, **clean_settings(settings)}


def save_config(path: str, settings: dict) -> dict:
    """Write the config atomically (tmp + replace). Returns what was written."""
    if not path or not str(path).strip():
        raise DepositionError("No file chosen")
    target = Path(path)
    if target.suffix.lower() != ".json":
        target = target.with_name(target.name + ".json")
    cfg = build_config(settings)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.replace(tmp, target)
    return {"path": str(target), "config": cfg}


def load_config(path: str) -> dict:
    p = Path(str(path or "").strip())
    if not p.is_file():
        raise DepositionError(f"Config not found: {p}")
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError) as exc:
        raise DepositionError(f"Cannot read {p.name}: {exc}")
    if not isinstance(data, dict) or data.get("kind") != KIND:
        raise DepositionError(f"{p.name} is not an On-Demand Deposition config")
    return clean_settings(data)


def drop_missing(cfg: dict, scripts: set[str], trackers: set[str]) -> tuple[dict, list[str]]:
    """Empty any slot or tracker that no longer exists, and say which."""
    notes = []
    for slot, name in cfg["scripts"].items():
        if name and name not in scripts:
            notes.append(f"script '{name}' ({slot}) no longer exists")
            cfg["scripts"][slot] = ""
    for role, name in cfg["trackers"].items():
        if name and name not in trackers:
            notes.append(f"tracker '{name}' ({role}) no longer exists")
            cfg["trackers"][role] = ""
    return cfg, notes


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _n_channels(rows: list[dict]) -> int:
    n = 0
    for r in rows:
        n = max(n, len(r.get("pressures_at_deposit_mbar") or []),
                max((c["channel"] for c in r.get("pressure_commands") or []), default=0))
    return n


def csv_header(n_channels: int) -> list[str]:
    return (["cycle", "phase", "pushes", "size_px", "size_um", "volume_nl", "x", "y", "z"]
            + [f"P{i}_generate_peak_mbar" for i in range(1, n_channels + 1)]
            + [f"P{i}_at_deposit_mbar" for i in range(1, n_channels + 1)]
            + ["deposited_at"])


def csv_row(row: dict, n_channels: int) -> list:
    d = row.get("droplet") or {}
    pos = row.get("position") or {}
    peaks: dict[int, float] = {}
    for c in row.get("pressure_commands") or []:
        if c["stage"] == "generate":
            peaks[c["channel"]] = max(peaks.get(c["channel"], c["mbar"]), c["mbar"])
    at = row.get("pressures_at_deposit_mbar") or []
    return ([row["cycle"], row["phase"], row["pushes"], d.get("width_px"), d.get("width_um"),
             d.get("volume_nl"), pos.get("x"), pos.get("y"), pos.get("z")]
            + [peaks.get(i) for i in range(1, n_channels + 1)]
            + [at[i - 1] if i <= len(at) else None for i in range(1, n_channels + 1)]
            + [row["deposited_at"]])


def write_results(folder: str | Path, rows: list[dict], settings: dict) -> None:
    """The deposition table, plus where each droplet landed and the pressures
    applied, beside the recording it was made during. Rewritten whole after
    every cycle (atomically), so it is complete at any moment."""
    folder = Path(folder)
    meta = {"kind": KIND, "version": VERSION,
            "note": "x, y, z are the stage position when the droplet was deposited; "
                    "pressure_commands is every set_pressure issued during the cycle's "
                    "generate and push stages; pressures_at_deposit_mbar is each pump's "
                    "setpoint at that moment; sizes are px, or um when the objective is calibrated",
            "settings": settings, "rows": rows}
    _atomic_write(folder / RESULTS_JSON, json.dumps(meta, indent=2))
    n = _n_channels(rows)
    out = folder / RESULTS_CSV
    tmp = out.with_name(out.name + ".tmp")
    with open(tmp, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(csv_header(n))
        for r in rows:
            w.writerow(["" if v is None else v for v in csv_row(r, n)])
    os.replace(tmp, out)


class DepositionRunner:
    """One asyncio task running the cycle. Dependencies:

    run_script(name)  awaitable, finishes when the script has
    get_live(name)    the tracker's `live_state()` dict, or None if absent
    stop_script()     stops the script currently running
    snapshot()        {"position": {x, y, z}, "pressures": [mBar...], "record_dir": path | None}
                      taken when a droplet is deposited; results are written
                      only while `record_dir` is set (a recording is running)
    """

    def __init__(self, run_script: Callable[[str], Awaitable[None]],
                 get_live: Callable[[str], dict | None],
                 stop_script: Callable[[], None] = lambda: None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 log: Callable[[str], None] = lambda msg: None,
                 snapshot: Callable[[], dict] = lambda: {}):
        self._snapshot = snapshot
        self._run_script, self._get_live = run_script, get_live
        self._stop_script, self._clock, self._sleep = stop_script, clock, sleep
        self._log = log
        self._task: asyncio.Task | None = None
        self.settings: dict | None = None
        self._reset()

    def _reset(self) -> None:
        self.stage = None
        self.phase = None          # tip state read at the start of the cycle
        self.cycle = 0
        self.pushes = 0
        self.error = ""
        self.tip_state = None
        self.last_droplet = None
        self.history: deque = deque(maxlen=HISTORY_LEN)
        self._cmds: list[dict] = []
        self._cycle_t0 = 0.0
        # One list per recording folder: a recording started mid-loop gets only
        # the cycles deposited after it began.
        self._results: dict[str, list[dict]] = {}

    def on_command(self, event: dict) -> None:
        """Bus handler for executed commands: keeps the pressure orders issued
        while a cycle is generating or pushing."""
        if not self.running or event.get("name") != "set_pressure" or self.stage not in ("generate", "push"):
            return
        self._cmds.append({"stage": self.stage, "t_s": round(self._clock() - self._cycle_t0, 3),
                           "channel": int(event["channel"]), "mbar": float(event["pressure"]),
                           "sent": bool(event.get("hardware_sent"))})

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def status(self) -> dict:
        return {"running": self.running, "stage": self.stage, "phase": self.phase,
                "cycle": self.cycle, "pushes": self.pushes, "tip_state": self.tip_state,
                "last_droplet": self.last_droplet, "history": list(self.history),
                "error": self.error}

    # ── control ────────────────────────────────────────────────
    def start(self, settings: dict) -> None:
        if self.running:
            raise DepositionError("The loop is already running")
        cfg = clean_settings(settings)
        tip = cfg["trackers"]["tip"]
        if not tip:
            raise DepositionError("Choose the tip (line) tracker first")
        if self._get_live(tip) is None:
            raise DepositionError(f"Tracker '{tip}' does not exist")
        self.settings = cfg
        self._reset()
        self._task = asyncio.get_running_loop().create_task(self._main())

    async def stop(self) -> None:
        task = self._task
        if task is None or task.done():
            return
        task.cancel()
        self._stop_script()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        self.stage = None
        self._log("Stopped")

    # ── the cycle ──────────────────────────────────────────────
    async def _main(self) -> None:
        try:
            while True:
                await self._cycle()
        except asyncio.CancelledError:
            raise
        except DepositionError as exc:
            self.error = str(exc)
            self._log(f"Stopped: {exc}")
        except Exception as exc:   # a script error, a tracker vanishing
            self.error = f"{type(exc).__name__}: {exc}"
            self._log(f"Stopped: {self.error}")
        finally:
            self.stage = None

    def _live(self, role: str) -> dict | None:
        name = self.settings["trackers"][role]
        return self._get_live(name) if name else None

    async def _stable_tip(self) -> str:
        """The tip state once it has read the same for `debounce_ms`."""
        cfg = self.settings
        hold = cfg["debounce_ms"] / 1000.0
        limit = self._clock() + max(5.0, hold * 20)
        last = since = None
        while True:
            live = self._live("tip")
            if live is None:
                raise DepositionError("The tip tracker disappeared")
            state = tip_label(live["active"], cfg["invert"])
            now = self._clock()
            if state != last:
                last, since = state, now
            if now - since >= hold:
                self.tip_state = state
                return state
            if now > limit:
                raise DepositionError("The tip reading never settled; raise the debounce or check the tracker")
            await self._sleep(POLL_S)

    async def _script(self, slot: str) -> None:
        name = self.settings["scripts"][slot]
        if not name:
            raise DepositionError(f"No script chosen for '{slot.replace('_', ' ')}'")
        await self._run_script(name)

    async def _cycle(self) -> None:
        cfg = self.settings
        self.stage, self.pushes = "check", 0
        self._cmds, self._cycle_t0 = [], self._clock()
        s0 = await self._stable_tip()
        self.phase = s0

        self.stage = "generate"
        before = self._live("droplet")
        await self._script("generate")
        await self._sleep(cfg["settle_generate_ms"] / 1000.0)
        droplet = self._droplet_since(before)

        self.stage = "push"
        started = self._clock()
        state = await self._stable_tip()
        while state == s0:
            if self.pushes >= cfg["max_pushes"]:
                raise DepositionError(f"Tip still reads {s0} after {self.pushes} pushes")
            if self._clock() - started > cfg["timeout_s"]:
                raise DepositionError(f"Tip still reads {s0} after {cfg['timeout_s']:g} s")
            await self._script("push_water")
            self.pushes += 1
            await self._sleep(cfg["settle_push_ms"] / 1000.0)
            state = await self._stable_tip()

        # The droplet is on the slide now; note where, before the stage moves.
        snap = self._snapshot() or {}
        deposited_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
        self.stage = "move"
        await self._script("move_oil" if s0 == TIP_WATER else "move_water")

        self.cycle += 1
        row = {"cycle": self.cycle, "phase": s0, "pushes": self.pushes, "droplet": droplet}
        self.history.append(row)
        self._save_row({**row, "position": snap.get("position"),
                        "pressures_at_deposit_mbar": snap.get("pressures"),
                        "pressure_commands": list(self._cmds), "deposited_at": deposited_at,
                        "deposited_at_unix": round(time.time(), 3)}, snap.get("record_dir"))
        self._log(f"Cycle {self.cycle} ({s0}): {self.pushes} pushes")

    def _save_row(self, row: dict, folder) -> None:
        """Append to the recording's results, if one is running. A failed write
        is logged, not fatal: the loop matters more than its log."""
        if not folder:
            return
        rows = self._results.setdefault(str(folder), [])
        rows.append(row)
        try:
            write_results(folder, rows, self.settings)
        except OSError as exc:
            self._log(f"Could not write results to {folder}: {exc}")

    def _droplet_since(self, before: dict | None) -> dict | None:
        """The droplet the array counted during Generate, if it counted one."""
        after = self._live("droplet")
        if before is None or after is None or after["count"] <= before["count"]:
            return None
        scale = after.get("um_per_px")
        width = after["width_px"]
        droplet = {"width_px": width,
                   "width_um": None if (width is None or not scale) else width * scale,
                   "volume_nl": after["volume_nl"]}
        self.last_droplet = droplet
        return droplet
