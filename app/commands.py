"""Shared command registry, validation, parsing, and device dispatch."""
from __future__ import annotations
import json, math, re, shlex
from difflib import get_close_matches
from typing import Any
from .logging_bus import log_event
from .state import bus, state, state_lock


def _p(kind, **kw):
    return {"type": kind, **kw}

COMMANDS: dict[str, dict] = {
    "set_pressure": {"summary": "Set a pump channel's desired pressure", "params": {
        "channel": _p("integer", minimum=1, required=True),
        "pressure": _p("number", minimum=0, required=True)},
        "example": {"set_pressure": {"channel": 1, "pressure": 100}}},
    "zero_pressure": {"summary": "Set a pump desired pressure to zero", "params": {
        "channel": _p("integer", minimum=1, required=True)},
        "example": {"zero_pressure": {"channel": 1}}},
    "wait": {"summary": "Wait for milliseconds", "params": {
        "ms": _p("number", minimum=0, default=0)}, "example": {"wait": 500}},
    # P24: pred_wait. `wait ms` sleeps for ms AFTER the previous command has
    # already finished, so the gap between two actions is ms + (processing time).
    # In a closed loop that drift is the whole error budget: at a 100 ms period
    # with 4 ms of filter/tracker/script work, every action lands 4 ms late and
    # the errors accumulate. pred_wait subtracts the time already spent since
    # the trigger that started this step, so the ACTION-to-ACTION interval is
    # the ms asked for. See scripts.py: _TRIGGER.
    "pred_wait": {"summary": "Wait, compensating for the time already elapsed "
                             "since the trigger that started this step",
                  "params": {"ms": _p("number", minimum=0, default=0)},
                  "example": {"pred_wait": 500}},
    "loop": {"summary": "Repeat nested commands", "params": {
        "count": _p("integer", minimum=1, default=1),
        "commands": _p("commands", default=[])},
        "example": {"loop": {"count": 3, "commands": [{"wait": 100}]}}},
    "move_abs": {"summary": "Move a stage axis to an absolute position", "params": {
        "axis": _p("choice", choices=["x", "y", "z"], required=True),
        "distance": _p("number", required=True)},
        "example": {"move_abs": {"axis": "z", "distance": 0}}},
    "move_rel": {"summary": "Move a stage axis by a relative distance", "params": {
        "axis": _p("choice", choices=["x", "y", "z"], required=True),
        "distance": _p("number", required=True)},
        "example": {"move_rel": {"axis": "z", "distance": 55}}},
    "move_wait": {"summary": "Move absolutely and wait 150 ms", "params": {
        "axis": _p("choice", choices=["x", "y", "z"], required=True),
        "distance": _p("number", required=True)},
        "example": {"move_wait": {"axis": "z", "distance": 100}}},
    "set_stage": {"summary": "Set stage motion settings", "params": {
        "axis": _p("choice", choices=["x", "y", "z"], required=True),
        "speed": _p("number", minimum=1), "accel": _p("number", minimum=1),
        "stepsize": _p("number", minimum=1)},
        "example": {"set_stage": {"axis": "z", "speed": 1000, "accel": 500, "stepsize": 100}}},
    "stage_zero": {"summary": "Move one axis to 0, or with axis all re-origin every axis at its current position", "params": {
        "axis": _p("choice", choices=["x", "y", "z", "all"], default="all")},
        "example": {"stage_zero": {"axis": "z"}}},
}
for _axis in ("x", "y", "z"):
    COMMANDS[f"move_{_axis}"] = {
        "summary": f"Move stage {_axis.upper()} by a relative distance",
        "params": {"distance": _p("number", required=True)},
        "example": {f"move_{_axis}": 10}}


class CommandError(ValueError):
    pass


def registry_payload():
    return [{"name": name, **spec} for name, spec in COMMANDS.items()]


def _suggest(name):
    matches = get_close_matches(name, COMMANDS, n=1, cutoff=0.55)
    return matches[0] if matches else None


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# ── Script variables ────────────────────────────────────────────
# A variable is the string "$name" where a number goes. A script that has one
# is a template: it is saved and listed, but only runs once every variable has
# a value (bind_vars). Array-wise automatic mode is what supplies them.
_VAR_RE = re.compile(r"^\$[A-Za-z_][A-Za-z0-9_]*$")


def is_var(value) -> bool:
    return isinstance(value, str) and bool(_VAR_RE.match(value))


def script_vars(script) -> list[str]:
    """Every variable name in a script, in order of first use."""
    names: list[str] = []
    def walk(v):
        if is_var(v):
            if v[1:] not in names: names.append(v[1:])
        elif isinstance(v, dict):
            for x in v.values(): walk(x)
        elif isinstance(v, list):
            for x in v: walk(x)
    walk(script)
    return names


def bind_vars(script, values: dict):
    """A copy of `script` with every variable replaced by its number, then
    validated like any other script (so a bound pressure below 0 is refused)."""
    def sub(v):
        if is_var(v):
            if v[1:] not in values: raise CommandError(f"Variable {v[1:]} has no value")
            n = values[v[1:]]
            return int(n) if isinstance(n, float) and n.is_integer() else n
        if isinstance(v, dict): return {k: sub(x) for k, x in v.items()}
        if isinstance(v, list): return [sub(x) for x in v]
        return v
    return validate_script(sub(script))


def _coerce(spec, value, path, allow_vars=False):
    kind = spec.get("type", "number")
    if kind == "commands":
        if not isinstance(value, list): raise CommandError(f"{path} must be an array")
        validate_script(value, allow_vars)
        return value
    if is_var(value):
        if kind not in ("integer", "number"): raise CommandError(f"{path} cannot be a variable")
        if not allow_vars: raise CommandError(f"Variable {value[1:]} has no value")
        return value
    if kind == "choice" and value not in spec.get("choices", []):
        raise CommandError(f"{path} must be one of {', '.join(spec['choices'])}")
    if kind == "integer":
        if isinstance(value, str) and value.strip().lstrip("-").isdigit(): value = int(value)
        if not isinstance(value, int) or isinstance(value, bool): raise CommandError(f"{path} must be an integer")
    elif kind == "number":
        if isinstance(value, str):
            try: value = float(value)
            except ValueError as exc: raise CommandError(f"{path} must be a number") from exc
        if not _is_number(value): raise CommandError(f"{path} must be a finite number")
        value = float(value)
    if "minimum" in spec and value < spec["minimum"]: raise CommandError(f"{path} must be >= {spec['minimum']}")
    if "maximum" in spec and value > spec["maximum"]: raise CommandError(f"{path} must be <= {spec['maximum']}")
    return value


def validate_command(command, allow_vars=False):
    if not isinstance(command, dict) or len(command) != 1:
        raise CommandError("Each command must be an object with exactly one key")
    name, raw = next(iter(command.items()))
    if name not in COMMANDS:
        suggestion = _suggest(name)
        raise CommandError(f'Unknown command "{name}".' + (f' Did you mean "{suggestion}"?' if suggestion else ""))
    params = COMMANDS[name]["params"]
    bare = _is_number(raw) or is_var(raw)
    if name in ("wait", "pred_wait") and bare: raw = {"ms": raw}
    if name.startswith("move_") and name not in ("move_abs", "move_rel", "move_wait") and bare: raw = {"distance": raw}
    if not isinstance(raw, dict): raise CommandError(f"{name} parameters must be an object")
    unknown = set(raw) - set(params)
    if unknown: raise CommandError(f"Unknown parameter(s) for {name}: {', '.join(sorted(unknown))}")
    value = {}
    for key, spec in params.items():
        if key in raw: value[key] = _coerce(spec, raw[key], key, allow_vars)
        elif spec.get("required"): raise CommandError(f"{name}.{key} is required")
        elif "default" in spec: value[key] = spec["default"]
    return name, value


def validate_script(script, allow_vars=False):
    if not isinstance(script, list): raise CommandError("Script must be a JSON array of commands")
    for command in script: validate_command(command, allow_vars)
    return script


def parse_console_input(text: str):
    """Parse one JSON command/list or shell-like `command key=value` syntax."""
    text = (text or "").strip()
    if not text: raise CommandError("Command is empty")
    if text.startswith(("{", "[")):
        value = json.loads(text)
        return value if isinstance(value, list) else [value]
    tokens = shlex.split(text)
    if not tokens: raise CommandError("Command is empty")
    name, raw = tokens[0], {}
    for token in tokens[1:]:
        if "=" not in token: raise CommandError(f"Expected key=value, got {token!r}")
        key, value = token.split("=", 1)
        try: value = json.loads(value)
        except json.JSONDecodeError: pass
        raw[key] = value
    return [{name: raw}]


def _emit_command(name, value, hardware_sent, detail=""):
    fields = {"command": name, "params": value, "hardware_sent": hardware_sent}
    log_event("COMMANDS", f"{name} {value}" + (f" — {detail}" if detail else ""), **fields)
    bus.emit("command", {"name": name, **value, "hardware_sent": hardware_sent})


def execute_hardware_command(command, pumps=None, stage=None):
    """Validate and execute the non-wait portion of a command."""
    name, value = validate_command(command)
    if name == "set_pressure":
        channel = int(value["channel"]) - 1
        pressure = float(value["pressure"])
        with state_lock:
            while len(state.pump_setpoints) <= channel: state.pump_setpoints.append(0.0)
            state.pump_setpoints[channel] = pressure
        sent, detail = False, "pump hardware unavailable; desired state only"
        if pumps is not None and channel < pumps.num_channels:
            # set_pressure reports whether the controller took the order; a
            # controller that predates that returns None, which counts as sent.
            sent = pumps.set_pressure(channel, pressure) is not False
            detail = "" if sent else "the pump REJECTED the order (see the PUMPS log); setpoint not applied"
            if not sent:
                with state_lock:
                    state.last_error = f"Pump channel {channel + 1} rejected {pressure:g} mBar"
        _emit_command(name, value, sent, detail)
    elif name == "zero_pressure":
        return execute_hardware_command({"set_pressure": {"channel": value["channel"], "pressure": 0}}, pumps, stage)
    elif name in ("move_abs", "move_wait"):
        axis, distance = value["axis"], float(value["distance"])
        with state_lock:
            setattr(state, f"stage_desired_{axis}", distance)
        sent = stage is not None
        if sent: stage.move_abs(axis, distance)
        _emit_command(name, value, sent, "" if sent else "stage hardware unavailable; desired state only")
    elif name == "move_rel":
        axis, distance = value["axis"], float(value["distance"])
        with state_lock:
            setattr(state, f"stage_desired_{axis}", getattr(state, f"stage_desired_{axis}") + distance)
        sent = stage is not None
        if sent: stage.move_rel(axis, distance)
        _emit_command(name, value, sent, "" if sent else "stage hardware unavailable; desired state only")
    elif name.startswith("move_"):
        axis, distance = name.removeprefix("move_"), float(value["distance"])
        with state_lock:
            setattr(state, f"stage_desired_{axis}", getattr(state, f"stage_desired_{axis}") + distance)
        sent = stage is not None
        if sent: stage.move_rel(axis, distance)
        _emit_command(name, value, sent, "" if sent else "stage hardware unavailable; desired state only")
    elif name == "set_stage":
        axis = value["axis"]
        with state_lock:
            settings = state.stage_settings.setdefault(axis, {})
            for key in ("speed", "accel", "stepsize"):
                if key in value: settings[key] = value[key]
        sent = stage is not None
        if sent: stage.set_settings(axis, speed=value.get("speed"), accel=value.get("accel"), stepsize=value.get("stepsize"))
        _emit_command(name, value, sent, "" if sent else "stage hardware unavailable; desired settings only")
    elif name == "stage_zero":
        axes = ("x", "y", "z") if value["axis"] == "all" else (value["axis"],)
        with state_lock:
            for axis in axes: setattr(state, f"stage_desired_{axis}", 0.0)
        sent = stage is not None
        if sent: stage.zero(None if value["axis"] == "all" else value["axis"])
        _emit_command(name, value, sent, "" if sent else "stage hardware unavailable; desired state only")
    return {"name": name, "value": value}
