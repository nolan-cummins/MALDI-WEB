"""Per-frame and high-rate hardware CSV data recording.

Decoupled logging streams:
  - data_frames.csv: per-frame camera/filter/tracker telemetry at the capture frame rate.
  - data_hardware.csv: physical device telemetry (pumps, stage) polled at >= 100 Hz.
  - data.events.jsonl: discrete events, hardware commands, setpoints.
  - data.csv: combined legacy format for backwards compatibility with existing pipelines.

Uses persistent buffered file handles with periodic flushing to eliminate NTFS file-lock
contention, and robust exception boundaries so writer threads never die silently.
"""
from __future__ import annotations

import csv
import json
import sys
import time
import threading
import queue
from pathlib import Path


class DataLogger:
    def __init__(self, path: str, stage, pipeline, engine, state, state_lock):
        self.path = path
        base_path = Path(path)
        self.frames_path = str(base_path.with_name("data_frames.csv"))
        self.hardware_path = str(base_path.with_name("data_hardware.csv"))
        self.events_path = str(base_path.with_suffix(".events.jsonl"))

        self.dropped = 0
        self._stage = stage
        self._pipeline = pipeline
        self._engine = engine
        self._state = state
        self._lock = state_lock

        self._frame_n = 0
        self._hw_n = 0
        self._rows_written = 0
        self._frame_rows_written = 0
        self._hw_rows_written = 0
        self._events_written = 0
        self._write_lock = threading.Lock()

        # Schema definitions
        self._frame_fields = [
            "frame", "source_frame", "timestamp", "perf_counter_ns", "bit_depth",
            "filter_adaptthresh", "filter_bilateral", "filter_clahe", "filter_fastnlmeans",
            "filter_frame_diff", "filter_gaussian", "filter_histogram_mask", "filter_invert",
            "filter_log_transform", "filter_threshold",
        ]
        self._hw_fields = [
            "perf_counter_ns", "timestamp", "source_frame",
            "pump1_pressure", "pump1_setpoint", "pump2_pressure", "pump2_setpoint",
            "stage_x", "stage_x_accel", "stage_x_speed", "stage_x_stepsize",
            "stage_y", "stage_y_accel", "stage_y_speed", "stage_y_stepsize",
            "stage_z", "stage_z_accel", "stage_z_speed", "stage_z_stepsize",
        ]
        self._legacy_fields = [
            "bit_depth", "filter_adaptthresh", "filter_bilateral", "filter_clahe",
            "filter_fastnlmeans", "filter_frame_diff", "filter_gaussian", "filter_histogram_mask",
            "filter_invert", "filter_log_transform", "filter_threshold", "frame", "perf_counter_ns",
            "pump1_pressure", "pump1_setpoint", "pump2_pressure", "pump2_setpoint", "source_frame",
            "stage_x", "stage_x_accel", "stage_x_speed", "stage_x_stepsize",
            "stage_y", "stage_y_accel", "stage_y_speed", "stage_y_stepsize",
            "stage_z", "stage_z_accel", "stage_z_speed", "stage_z_stepsize", "timestamp",
        ]

        # Include any configured tracker fields in the initial schema
        trk_fields = []
        if self._engine and hasattr(self._engine, "trackers"):
            for tracker in self._engine.trackers.values():
                prefix = f"trk_{tracker.name}_"
                for sub in ("type", "enabled", "active", "intensity", "edge",
                            "last_action", "count", "speed_px_s", "width_px", "droplet_id"):
                    trk_fields.append(prefix + sub)

        self._frame_fields.extend(trk_fields)
        self._legacy_fields.extend(trk_fields)

        # Unbounded queue for row/event objects
        self._queue: queue.Queue = queue.Queue()

        # File handles (persistent, buffered)
        self._frames_fh = None
        self._hw_fh = None
        self._events_fh = None
        self._legacy_fh = None

        self._thread = threading.Thread(target=self._writer_loop, name="datalogger-writer", daemon=True)
        self._thread.start()

    @property
    def rows_written(self) -> int:
        """Legacy row count (matches frames written to data.csv)."""
        return self._rows_written

    @property
    def frame_rows_written(self) -> int:
        return self._frame_rows_written

    @property
    def hardware_rows_written(self) -> int:
        return self._hw_rows_written

    @property
    def rows_queued(self) -> int:
        return self._frame_n

    def on_frame(self, _frame=None, source_frame=None, perf_ns=None):
        """`perf_ns`: perf_counter_ns when the frame was grabbed. Without it
        the row is stamped now, which is late by the frame's time in the feed."""
        try:
            self._append_frame_row(source_frame, perf_ns)
        except Exception as e:
            print(f"[datalogger] on_frame error: {e}", file=sys.stderr)

    def on_hardware(self, record: dict):
        try:
            self._hw_n += 1
            self._queue.put_nowait(("hardware", record))
        except queue.Full:
            self.dropped += 1
        except Exception as e:
            print(f"[datalogger] on_hardware error: {e}", file=sys.stderr)

    def _append_frame_row(self, source_frame=None, perf_ns=None):
        perf_now = time.perf_counter_ns()
        perf = perf_now if perf_ns is None else int(perf_ns)
        # The wall time of the grab, from the same offset: both time columns
        # describe the capture, not this row being written.
        now = time.time() - (perf_now - perf) / 1e9
        with self._lock:
            s = self._state
            bit_depth = getattr(s, "camera_bit_depth", 8)
            sx = s.stage_x
            sy = s.stage_y
            sz = s.stage_z
            pressures = list(s.pump_pressures) if hasattr(s, "pump_pressures") else []
            setpoints = list(s.pump_setpoints) if hasattr(s, "pump_setpoints") else []

        # ── 1. Frame-Domain Row (data_frames.csv) ───────────────────────────
        frame_row = {
            "frame": self._frame_n,
            "source_frame": source_frame,
            "timestamp": round(now, 6),
            "perf_counter_ns": perf,
            "bit_depth": bit_depth,
        }
        for filt in self._pipeline.filters:
            frame_row[f"filter_{filt['name']}"] = json.dumps(filt["params"]) if filt["enabled"] else ""

        if self._engine and hasattr(self._engine, "trackers"):
            for tracker in self._engine.trackers.values():
                prefix = f"trk_{tracker.name}_"
                result = tracker.last_result
                frame_row[prefix + "type"] = getattr(tracker, "type", "gate")
                frame_row[prefix + "enabled"] = tracker.enabled
                frame_row[prefix + "active"] = getattr(tracker, "_prev_active", False)
                frame_row[prefix + "intensity"] = round(result.intensity_a, 2) if result else ""
                frame_row[prefix + "edge"] = result.edge_event if result else ""
                frame_row[prefix + "last_action"] = getattr(tracker, "last_action", "")
                frame_row[prefix + "count"] = getattr(tracker, "_count", "")
                speed = getattr(tracker, "_speed", None)
                frame_row[prefix + "speed_px_s"] = round(speed, 3) if speed is not None else ""
                width = getattr(tracker, "_width", None)
                frame_row[prefix + "width_px"] = round(width, 3) if width is not None else ""
                frame_row[prefix + "droplet_id"] = getattr(result, "droplet_id", None) if result else None

        # ── 2. Legacy Combined Row (data.csv) ─────────────────────────────────
        legacy_row = dict(frame_row)
        legacy_row["stage_x"] = sx
        legacy_row["stage_y"] = sy
        legacy_row["stage_z"] = sz
        if self._stage is not None:
            settings = getattr(self._stage, "settings", {}) or {}
            for ax in ("x", "y", "z"):
                cfg = settings.get(ax, {}) or {}
                legacy_row[f"stage_{ax}_speed"] = cfg.get("speed", "")
                legacy_row[f"stage_{ax}_accel"] = cfg.get("accel", "")
                legacy_row[f"stage_{ax}_stepsize"] = cfg.get("stepsize", "")
        for i, (pressure, setpoint) in enumerate(zip(pressures, setpoints), start=1):
            legacy_row[f"pump{i}_pressure"] = "" if pressure is None else round(float(pressure), 3)
            legacy_row[f"pump{i}_setpoint"] = "" if setpoint is None else round(float(setpoint), 3)

        self._frame_n += 1
        try:
            self._queue.put_nowait(("frame", frame_row, legacy_row))
        except queue.Full:
            self.dropped += 1

    def _writer_loop(self):
        try:
            # Persistent buffered file handles
            self._frames_fh = open(self.frames_path, "w", newline="", buffering=64 * 1024, encoding="utf-8")
            self._hw_fh = open(self.hardware_path, "w", newline="", buffering=64 * 1024, encoding="utf-8")
            self._legacy_fh = open(self.path, "w", newline="", buffering=64 * 1024, encoding="utf-8")
            self._events_fh = open(self.events_path, "w", buffering=32 * 1024, encoding="utf-8")

            frames_writer = csv.DictWriter(
                self._frames_fh, fieldnames=self._frame_fields, extrasaction="ignore", restval=""
            )
            frames_writer.writeheader()
            self._frames_fh.flush()

            hw_writer = csv.DictWriter(
                self._hw_fh, fieldnames=self._hw_fields, extrasaction="ignore", restval=""
            )
            hw_writer.writeheader()
            self._hw_fh.flush()

            legacy_writer = csv.DictWriter(
                self._legacy_fh, fieldnames=self._legacy_fields, extrasaction="ignore", restval=""
            )
            legacy_writer.writeheader()
            self._legacy_fh.flush()
        except Exception as e:
            print(f"[datalogger] initialization error opening files: {e}", file=sys.stderr)

        last_flush = time.perf_counter()
        unflushed_count = 0

        while True:
            try:
                entry = self._queue.get()
                if entry is None:
                    break
                kind = entry[0]
                if kind is None:
                    break

                if kind == "frame":
                    _, f_row, leg_row = entry
                    if self._frames_fh:
                        frames_writer.writerow(f_row)
                    if self._legacy_fh:
                        legacy_writer.writerow(leg_row)
                    self._frame_rows_written += 1
                    self._rows_written += 1
                    unflushed_count += 1
                elif kind == "hardware":
                    _, hw_row = entry
                    if self._hw_fh:
                        hw_writer.writerow(hw_row)
                    self._hw_rows_written += 1
                    unflushed_count += 1
                elif kind == "event":
                    _, ev_item = entry
                    if self._events_fh:
                        self._events_fh.write(json.dumps(ev_item, separators=(",", ":")) + "\n")
                    self._events_written += 1
                    unflushed_count += 1

                # Periodic flush every 0.5s or every 100 rows
                now = time.perf_counter()
                if unflushed_count >= 100 or (now - last_flush) >= 0.5:
                    if self._frames_fh:
                        self._frames_fh.flush()
                    if self._hw_fh:
                        self._hw_fh.flush()
                    if self._legacy_fh:
                        self._legacy_fh.flush()
                    if self._events_fh:
                        self._events_fh.flush()
                    last_flush = now
                    unflushed_count = 0

            except Exception as e:
                print(f"[datalogger] error in writer loop: {e}", file=sys.stderr)
                time.sleep(0.001)

        # ── Flush and close handles upon exit ─────────────────────────────────
        for fh in (self._frames_fh, self._hw_fh, self._legacy_fh, self._events_fh):
            if fh:
                try:
                    fh.flush()
                    fh.close()
                except Exception:
                    pass

    def on_command(self, event):
        entry = {"wall_time": time.time(), "perf_counter_ns": time.perf_counter_ns(), **event}
        try:
            self._queue.put_nowait(("event", entry))
        except queue.Full:
            self.dropped += 1
        except Exception as e:
            print(f"[datalogger] on_command error: {e}", file=sys.stderr)

    def close(self, summary: dict | None = None):
        """Stop the writer, recording how the session ended."""
        ev = {"type": "recording_stop", "wall_time": time.time(), "perf_counter_ns": time.perf_counter_ns()}
        if summary:
            for k, v in summary.items():
                if k != "type":
                    ev[k] = v
        self._queue.put(("event", ev))
        self._queue.put(None)
        self._thread.join(timeout=30)
