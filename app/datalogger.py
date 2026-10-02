"""Per-frame CSV data recording (Qt parity): one row per frame, one column
per parameter — stage, pumps, filters, trackers. Rewrites the file on schema
growth (new tracker columns), which is rare; append-cheap otherwise."""
from __future__ import annotations
import csv, json, time, threading, queue
from pathlib import Path


class DataLogger:
    def __init__(self, path: str, stage, pipeline, engine, state, state_lock):
        self.path = path
        self.events_path = str(Path(path).with_suffix(".events.jsonl"))
        self.dropped = 0
        self._stage = stage
        self._pipeline = pipeline
        self._engine = engine
        self._state = state
        self._lock = state_lock
        self._rows: list[dict] = []
        self._fieldnames: list[str] = []
        self._frame_n = 0
        self._rows_written = 0
        self._last_flush = 0.0
        self._write_lock = threading.Lock()
        # P21: unbounded. Rows are small dicts, not 2.35 MB frames, so a whole
        # session's worth is a rounding error in memory — while a bounded queue
        # here silently lost rows whenever the writer fell behind, which is the
        # same defect the video path had. `rows_written` vs `_frame_n` is now
        # reported in the manifest so any loss is visible.
        self._queue: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._writer_loop, daemon=True)
        self._thread.start()

    @property
    def rows_written(self) -> int:
        return self._rows_written

    @property
    def rows_queued(self) -> int:
        return self._frame_n

    def on_frame(self, _frame=None, source_frame=None):
        try:
            self._append_row(source_frame)
        except Exception as e:
            print(f"[datalogger] error: {e}")

    def _append_row(self, source_frame=None):
        now = time.time(); perf = time.perf_counter_ns()
        with self._lock:
            s = self._state
            # `frame` is this logger's own row counter, sampled at the SOURCE
            # rate. `source_frame` is the capture thread's frame index — the same
            # number the recorder stamps on its output, so a row can be joined
            # to an encoded video frame. They are not interchangeable: at 100 Hz
            # source and 30 fps recording they advance at different rates.
            row = {"frame": self._frame_n, "source_frame": source_frame,
                   "timestamp": round(now, 6),
                   "perf_counter_ns": perf, "stage_x": s.stage_x,
                   # Every threshold, intensity and filter param below is in
                   # NATIVE units, so a row is not interpretable on its own: 2048
                   # is mid-grey at 12-bit and near-black at 8-bit. Recording the
                   # depth per row makes each row self-describing.
                   "bit_depth": getattr(s, "camera_bit_depth", 8),
                   "stage_y": s.stage_y, "stage_z": s.stage_z}
            pressures = list(s.pump_pressures); setpoints = list(s.pump_setpoints)
        if self._stage is not None:
            try: row["stage_x"], row["stage_y"], row["stage_z"] = self._stage.get_position()
            except Exception: pass
            settings = getattr(self._stage, "settings", {}) or {}
            for ax in ("x", "y", "z"):
                cfg = settings.get(ax, {})
                row[f"stage_{ax}_speed"] = cfg.get("speed", "")
                row[f"stage_{ax}_accel"] = cfg.get("accel", "")
                row[f"stage_{ax}_stepsize"] = cfg.get("stepsize", "")
        for i, (pressure, setpoint) in enumerate(zip(pressures, setpoints), start=1):
            row[f"pump{i}_pressure"] = "" if pressure is None else round(pressure, 3)
            row[f"pump{i}_setpoint"] = round(setpoint, 3)
        for filt in self._pipeline.filters:
            row[f"filter_{filt['name']}"] = json.dumps(filt["params"]) if filt["enabled"] else ""
        for tracker in self._engine.trackers.values():
            prefix = f"trk_{tracker.name}_"; result = tracker.last_result
            row[prefix + "type"] = getattr(tracker, "type", "gate")
            row[prefix + "enabled"] = tracker.enabled
            row[prefix + "active"] = getattr(tracker, "_prev_active", False)
            row[prefix + "intensity"] = round(result.intensity_a, 2) if result else ""
            row[prefix + "edge"] = result.edge_event if result else ""
            row[prefix + "last_action"] = getattr(tracker, "last_action", "")
            # M1: this used to call tracker.telemetry() -- the FULL websocket
            # payload, which rounds and copies the ~500-float spatial profile,
            # the raw profile, the quad and the contours, PER CSV ROW, on the
            # raw recording thread -- to read FOUR SCALARS. It showed up in
            # py-spy holding the GIL in _append_row while capture tried to make
            # its 1.77 ms turn. The four keys below are exactly what telemetry()
            # would return for them, read directly off the tracker's attributes
            # (same fields, same rounding): count, speed, width, droplet id.
            row[prefix + "count"] = getattr(tracker, "_count", "")
            speed = getattr(tracker, "_speed", None)
            row[prefix + "speed_px_s"] = round(speed, 3) if speed is not None else ""
            width = getattr(tracker, "_width", None)
            row[prefix + "width_px"] = round(width, 3) if width is not None else ""
            row[prefix + "droplet_id"] = getattr(result, "droplet_id", None) if result else None
        self._frame_n += 1
        try: self._queue.put_nowait(("row", row))
        except queue.Full: self.dropped += 1

    def _writer_loop(self):
        while True:
            entry = self._queue.get()
            # close() posts a bare None as the stop sentinel, so it must be
            # checked BEFORE the tuple unpack below. Unpacking first raised
            # TypeError: cannot unpack non-iterable NoneType, which killed the
            # writer thread on every recording stop — silently, since the thread
            # is a daemon and nothing joins it on this path. The final rows were
            # never flushed.
            if entry is None:
                break
            kind, item = entry
            if kind is None: break
            if kind == "event":
                with open(self.events_path, "a") as fh:
                    fh.write(json.dumps(item, separators=(",", ":")) + "\n")
                continue
            with self._write_lock:
                new_columns = [key for key in item if key not in self._fieldnames]
                if new_columns:
                    self._rows.append(item); self._fieldnames.extend(sorted(new_columns)); self._rewrite()
                else:
                    with open(self.path, "a", newline="") as fh:
                        csv.DictWriter(fh, fieldnames=self._fieldnames, extrasaction="ignore", restval="").writerow(item)
                    self._rows.append(item)
                self._rows_written += 1

    def on_command(self, event):
        entry = {"wall_time": time.time(), "perf_counter_ns": time.perf_counter_ns(), **event}
        try: self._queue.put_nowait(("event", entry))
        except queue.Full: self.dropped += 1

    def _rewrite(self):
        with open(self.path, "w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=self._fieldnames, extrasaction="ignore", restval="")
            writer.writeheader(); writer.writerows(self._rows)

    def close(self, summary: dict | None = None):
        """Stop the writer, optionally recording how the session ended.

        The bare `recording_stop` (type + wall_time) left the session folder
        unable to answer "did this finish cleanly?". The counts that answer it
        were written by SessionLogger to the GLOBAL rotating logs/session_*.jsonl,
        which rotates away -- so a session folder, its whole point being that it
        explains itself, could not say whether it ended on a stop command or on
        an encoder failure. The caller passes the counts in; they are merged into
        the same event so one line carries the whole ending.
        """
        ev = {"type": "recording_stop", "wall_time": time.time()}
        if summary:
            for k, v in summary.items():
                if k != "type":
                    ev[k] = v
        self._queue.put(("event", ev))
        self._queue.put(None)
        # Generous: on a large schema a rewrite can take a while, and joining
        # early would truncate the file this whole phase exists to protect.
        self._thread.join(timeout=120)
