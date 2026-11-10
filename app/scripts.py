"""JSON script engine + CRUD API helpers."""
from __future__ import annotations
import json, asyncio, time
from pathlib import Path
from typing import Any
from .atomic import atomic_write
from .commands import (CommandError, execute_hardware_command, script_vars,
                       validate_command, validate_script)
from .logging_bus import log_event


class ScriptError(Exception):
    """Raised on script execution error."""


async def sleep_exact(seconds: float) -> None:
    """Sleep that does not return early.

    asyncio.sleep can. Its clock (time.monotonic) ticks every 15.6 ms on
    Windows, and the loop runs any timer due within one tick as soon as it
    wakes for anything else, which in this server is constantly. Measured here:
    a 30 ms `wait` took anywhere from 12 to 32 ms, and a 10 ms one took 0.5 ms.

    The bulk still goes through asyncio. The remainder is slept on a worker
    thread, which releases the GIL; spinning on the loop for it would not, and
    the capture thread needs the GIL every couple of milliseconds.
    """
    end = time.perf_counter() + seconds
    await asyncio.sleep(seconds)
    remaining = end - time.perf_counter()
    if remaining > 0.0002:
        await asyncio.get_running_loop().run_in_executor(None, time.sleep, remaining)


class ScriptEngine:
    """Async script executor. Drives pump + stage from JSON command list."""

    def __init__(self, pumps: Any, stage: Any):
        self.pumps = pumps
        self.stage = stage
        self.running = False
        self._task: asyncio.Task | None = None
        # P24: when the CURRENT step's step-clock started. pred_wait needs to
        # know how much of its interval has already been spent, and "already"
        # means since the thing that caused this step — the tracker's edge, or
        # the previous command if no trigger was supplied.
        #
        # The clock is set by mark_trigger() at the moment an edge hands the
        # script over, using the tracker frame's own capture timestamp where one
        # exists. Setting it at script start instead would silently include the
        # queueing delay between the edge and the task being scheduled, which is
        # exactly the latency pred_wait exists to remove.
        self._trigger: float | None = None
        # Called as on_step(name, value, perf_counter_ns) just before each
        # command acts (waits included; a loop's children, not the loop).
        # Set by whoever wants the run's timeline, cleared by them after.
        self.on_step = None

    def mark_trigger(self, at: float | None = None) -> None:
        """Start the step clock. Called by the edge handler, before run()."""
        self._trigger = time.perf_counter() if at is None else at

    async def run(self, script: list[dict]) -> None:
        if self.running:
            raise ScriptError("Script already running")
        # The one guard for templates: every way of running a script ends here.
        unbound = script_vars(script)
        if unbound:
            raise ScriptError(f"Script uses variables ({', '.join(unbound)}); "
                              "run it from Array-wise automatic mode")
        try:
            script = validate_script(script)
        except CommandError as exc:
            raise ScriptError(str(exc)) from exc
        self.running = True
        log_event("SCRIPTS", f"Started ({len(script)} commands)")
        try:
            for cmd in script:
                if not self.running: break
                await self._execute(cmd)
        except ScriptError:
            raise
        except Exception as exc:
            raise ScriptError(f"Script error: {exc}") from exc
        finally:
            self.running = False
            log_event("SCRIPTS", "Finished")

    def stop(self):
        self.running = False
        if self._task:
            self._task.cancel()
            self._task = None

    async def _execute(self, cmd: dict) -> None:
        try:
            name, value = validate_command(cmd)
        except CommandError as exc:
            raise ScriptError(str(exc)) from exc
        if self.on_step is not None and name != "loop":
            self.on_step(name, value, time.perf_counter_ns())
        if name == "wait":
            # A plain `wait` is measured from the moment this line runs, so the
            # gap from the PREVIOUS action is ms plus whatever the previous step
            # cost. Clear the trigger: the step clock ends here.
            await sleep_exact(float(value["ms"]) / 1000.0)
            self._trigger = None
        elif name == "pred_wait":
            # P24: measure from the trigger, not from now.
            #
            # With no trigger marked (the script was run by hand from the console
            # rather than fired by a tracker edge) there is nothing to compensate
            # for, so this degrades to an ordinary wait instead of sleeping a
            # negative interval.
            if self._trigger is None:
                await sleep_exact(float(value["ms"]) / 1000.0)
            else:
                target = float(value["ms"]) / 1000.0
                elapsed = time.perf_counter() - self._trigger
                # Clamp at zero: when the pipeline cost more than the requested
                # interval the honest answer is "act now", not a negative sleep.
                await sleep_exact(max(0.0, target - elapsed))
            self._trigger = None
        elif name == "loop":
            for _ in range(int(value["count"])):
                if not self.running: break
                for sub_cmd in value["commands"]:
                    if not self.running: break
                    await self._execute(sub_cmd)
                # Each pass measures its interval from the end of the PREVIOUS
                # one, not from the original trigger — otherwise the first
                # iteration's compensation would be reused for every later one.
                # mark_trigger() here is a no-op for the first pass in effect:
                # _execute has already cleared _trigger, so this always sets a
                # fresh clock for the next iteration.
                self.mark_trigger()
        else:
            execute_hardware_command({name: value}, self.pumps, self.stage)
            if name == "move_wait": await sleep_exact(0.15)


# ── Script file CRUD ────────────────────────────────────────────

_VARS_CACHE: dict[str, tuple[tuple, list[str]]] = {}


def _vars_of(path: Path, stat) -> list[str]:
    """The script's variable names. Reading the file is the cost the list
    otherwise avoids, so it is paid once per version of the file."""
    key = (stat.st_mtime_ns, stat.st_size)
    hit = _VARS_CACHE.get(str(path))
    if hit and hit[0] == key:
        return hit[1]
    try:
        names = script_vars(json.loads(path.read_text()))
    except (OSError, ValueError):
        names = []
    _VARS_CACHE[str(path)] = (key, names)
    return names


def list_scripts(scripts_dir: Path) -> list[dict]:
    """Return list of {name, size, modified, vars} for .json scripts."""
    if not scripts_dir.is_dir():
        return []
    result = []
    for f in sorted(scripts_dir.iterdir()):
        if f.suffix == ".json" and f.is_file():
            stat = f.stat()
            result.append({
                "name": f.stem,
                "size": stat.st_size,
                "modified": stat.st_mtime,
                "vars": _vars_of(f, stat),
            })
    return result


def load_script(scripts_dir: Path, name: str) -> list[dict]:
    """Load a named script, return parsed JSON list."""
    path = scripts_dir / f"{name}.json"
    if not path.is_file():
        raise FileNotFoundError(f"Script '{name}' not found")
    with open(path) as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError("Script must be a JSON array of commands")
    try:
        return validate_script(data, allow_vars=True)
    except CommandError as exc:
        raise ValueError(str(exc)) from exc


def save_script(scripts_dir: Path, name: str, commands: list[dict]) -> None:
    """Save (create or overwrite) a script."""
    if not isinstance(commands, list):
        raise ValueError("Script must be a JSON array of commands")
    try:
        commands = validate_script(commands, allow_vars=True)
    except CommandError as exc:
        raise ValueError(str(exc)) from exc
    scripts_dir.mkdir(parents=True, exist_ok=True)
    path = scripts_dir / f"{name}.json"
    atomic_write(path, lambda f: json.dump(commands, f, indent=2))


def delete_script(scripts_dir: Path, name: str) -> None:
    """Delete a script file."""
    path = scripts_dir / f"{name}.json"
    if path.is_file():
        path.unlink()
    else:
        raise FileNotFoundError(f"Script '{name}' not found")
