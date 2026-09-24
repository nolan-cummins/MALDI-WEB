"""Per-frame CSV data recording (Qt parity): one row per frame, one column
per parameter — stage, pumps, filters, trackers. Rewrites the file on schema
growth (new tracker columns), which is rare; append-cheap otherwise."""
from __future__ import annotations
import csv, json, time, threading


class DataLogger:
    def __init__(self, path: str, stage, pipeline, engine, state, state_lock):
        self.path = path
        self._stage = stage
        self._pipeline = pipeline
        self._engine = engine
        self._state = state
        self._lock = state_lock
        self._rows: list[dict] = []
        self._fieldnames: list[str] = []
        self._frame_n = 0
        self._last_flush = 0.0
        self._write_lock = threading.Lock()

    def on_frame(self, _frame=None):
        try:
            self._append_row()
        except Exception as e:
            print(f"[datalogger] error: {e}")

    def _append_row(self):
        now = time.time()
        with self._lock:
            s = self._state
            row = {
                "frame": self._frame_n,
                "timestamp": round(now, 4),
                "stage_x": getattr(s, "stage_x", 0.0),
                "stage_y": getattr(s, "stage_y", 0.0),
                "stage_z": getattr(s, "stage_z", 0.0),
            }
            pressures = list(s.pump_pressures)
            setpoints = list(s.pump_setpoints)
        # measured positions straight from the controller when available
        try:
            x, y, z = self._stage.get_position()
            row["stage_x"], row["stage_y"], row["stage_z"] = x, y, z
        except Exception:
            pass
        settings = getattr(self._stage, "settings", {}) or {}
        for ax in ("x", "y", "z"):
            cfg = settings.get(ax, {})
            row[f"stage_{ax}_speed"] = cfg.get("speed", "")
            row[f"stage_{ax}_accel"] = cfg.get("accel", "")
            row[f"stage_{ax}_stepsize"] = cfg.get("stepsize", "")
        for i, (p, sp) in enumerate(zip(pressures, setpoints), start=1):
            row[f"pump{i}_pressure"] = round(p, 3)
            row[f"pump{i}_setpoint"] = round(sp, 3)
        for f in self._pipeline.filters:
            row[f"filter_{f['name']}"] = json.dumps(f["params"]) if f["enabled"] else ""
        for t in self._engine.trackers.values():
            pre = f"trk_{t.name}_"
            r = t.last_result
            row[pre + "enabled"] = t.enabled
            row[pre + "active"] = getattr(t, "_prev_active", False)
            row[pre + "intensity"] = round(r.intensity_a, 2) if r else ""
            row[pre + "edge"] = r.edge_event if r else ""
            row[pre + "last_action"] = getattr(t, "last_action", "")
            g = t.gates[0] if t.gates else None
            if g:
                row[pre + "ax"], row[pre + "ay"] = g.point_a
                row[pre + "bx"], row[pre + "by"] = g.point_b
                row[pre + "threshold"] = g.threshold
                row[pre + "hysteresis"] = g.hysteresis
                row[pre + "inverted"] = g.inverted
        self._frame_n += 1
        with self._write_lock:
            self._rows.append(row)
            new_cols = [k for k in row if k not in self._fieldnames]
            if new_cols:
                self._fieldnames.extend(sorted(new_cols))
                self._rewrite()
            elif now - self._last_flush > 0.5:
                self._rewrite()
                self._last_flush = now

    def _rewrite(self):
        with open(self.path, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=self._fieldnames, extrasaction="ignore", restval="")
            w.writeheader()
            w.writerows(self._rows)
        # ponytail: full rewrite per flush; fine to ~100k rows, upgrade =
        # append-only segments if recordings get very long

    def close(self):
        with self._write_lock:
            self._rewrite()