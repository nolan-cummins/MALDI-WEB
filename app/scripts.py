"""JSON script engine + CRUD API helpers."""
from __future__ import annotations
import json, asyncio, time
from pathlib import Path
from typing import Any, Callable


class ScriptError(Exception):
    """Raised on script execution error."""


class ScriptEngine:
    """Async script executor. Drives pump + stage from JSON command list."""

    def __init__(self, pumps: Any, stage: Any):
        self.pumps = pumps
        self.stage = stage
        self.running = False
        self._task: asyncio.Task | None = None

    async def run(self, script: list[dict]) -> None:
        if self.running:
            raise ScriptError("Script already running")
        self.running = True
        try:
            for cmd in script:
                if not self.running:
                    break
                await self._execute(cmd)
        except ScriptError:
            raise
        except Exception as e:
            raise ScriptError(f"Script error: {e}") from e
        finally:
            self.running = False

    def stop(self):
        self.running = False
        if self._task:
            self._task.cancel()
            self._task = None

    async def _execute(self, cmd: dict) -> None:
        if len(cmd) != 1:
            raise ScriptError(f"Each command must have exactly one key: {cmd}")
        key = list(cmd.keys())[0]
        value = cmd[key]

        if key == "set_pressure":
            channel = int(value.get("channel", 1)) - 1
            pressure = float(value.get("pressure", 0))
            self.pumps.set_pressure(channel, pressure)

        elif key == "wait":
            ms = float(value) if isinstance(value, (int, float)) else float(value.get("ms", 0))
            await asyncio.sleep(ms / 1000.0)

        elif key == "loop":
            count = int(value.get("count", 1))
            commands = value.get("commands", [])
            for _ in range(count):
                if not self.running:
                    break
                for sub_cmd in commands:
                    if not self.running:
                        break
                    await self._execute(sub_cmd)

        elif key in ("move_abs", "move_wait"):
            axis = value.get("axis", "x").lower()
            distance = float(value.get("distance", 0))
            self.stage.move_abs(axis, distance)
            if key == "move_wait":
                await asyncio.sleep(0.15)

        elif key == "move_rel":
            axis = value.get("axis", "x").lower()
            delta = float(value.get("distance", 0))
            self.stage.move_rel(axis, delta)

        elif key.startswith("move_"):
            axis = key.replace("move_", "")
            self.stage.move_rel(axis, float(value))

        elif key in ("speed_", "accel_"):
            pass  # optional — no-op for now

        else:
            print(f"[script] Unknown command: {key}")


# ── Script file CRUD ────────────────────────────────────────────

def list_scripts(scripts_dir: Path) -> list[dict]:
    """Return list of {name, size, modified} for .json scripts."""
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
    return data


def save_script(scripts_dir: Path, name: str, commands: list[dict]) -> None:
    """Save (create or overwrite) a script."""
    if not isinstance(commands, list):
        raise ValueError("Script must be a JSON array of commands")
    scripts_dir.mkdir(parents=True, exist_ok=True)
    path = scripts_dir / f"{name}.json"
    with open(path, "w") as f:
        json.dump(commands, f, indent=2)


def delete_script(scripts_dir: Path, name: str) -> None:
    """Delete a script file."""
    path = scripts_dir / f"{name}.json"
    if path.is_file():
        path.unlink()
    else:
        raise FileNotFoundError(f"Script '{name}' not found")
