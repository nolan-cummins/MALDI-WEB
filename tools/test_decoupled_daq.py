"""Unit test for 100 Hz decoupled hardware logging and frame-rate logging."""
from __future__ import annotations

import csv
import json
import sys
import time
import shutil
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.state import state, state_lock, next_source_frame_n, get_current_source_frame_n
from app.filters import FilterPipeline
from app.trackers import TrackerEngine
from app.datalogger import DataLogger
from app.hardware_poller import HardwarePoller


class MockPumps:
    initialized = True
    num_channels = 2
    setpoints = [100.0, 200.0]

    def get_pressure(self, idx: int) -> float:
        return 100.0 + idx * 10.0 + 0.123


class MockStage:
    is_connected = True
    settings = {
        "x": {"speed": 5000, "accel": 1000, "stepsize": 500},
        "y": {"speed": 4000, "accel": 800, "stepsize": 400},
        "z": {"speed": 3000, "accel": 600, "stepsize": 300},
    }

    def get_position(self):
        return (1234.0, 5678.0, 9012.0)

    def get_setpoints(self):
        return (1234.0, 5678.0, 9012.0)


def run_test():
    test_dir = Path("test_daq_output")
    if test_dir.exists():
        shutil.rmtree(test_dir)
    test_dir.mkdir(parents=True)

    csv_path = test_dir / "data.csv"
    pipeline = FilterPipeline()
    engine = TrackerEngine()
    stage = MockStage()
    pumps = MockPumps()

    datalogger = DataLogger(str(csv_path), stage, pipeline, engine, state, state_lock)

    # Initialize HardwarePoller targeting 100 Hz
    poller = HardwarePoller(
        lambda: pumps, lambda: stage, state, state_lock, watchdog=None,
        logger_getter=lambda: datalogger, target_hz=100.0
    )
    poller.start()

    # Simulate 30 fps camera frames while hardware runs at 100 Hz for 1 second
    print("[test] Recording for 1.0 second (30 frames vs ~100 hardware rows)...")
    with state_lock:
        state.recording = True

    start = time.perf_counter()
    frame_idx = 0
    while time.perf_counter() - start < 1.0:
        src_n = next_source_frame_n()
        datalogger.on_frame(source_frame=src_n)
        frame_idx += 1
        time.sleep(1.0 / 30.0)

    # Send a command event
    datalogger.on_command({"name": "test_event", "val": 42})
    time.sleep(0.05)

    with state_lock:
        state.recording = False
    poller.stop()
    datalogger.close({"reason": "test_complete"})

    print(f"[test] Closed. Rows written: {datalogger.rows_written}")
    print(f"[test] Frame rows written: {datalogger.frame_rows_written}")
    print(f"[test] Hardware rows written: {datalogger.hardware_rows_written}")
    print(f"[test] Events written: {datalogger._events_written}")

    # Check files exist
    assert csv_path.exists(), "data.csv does not exist"
    assert datalogger.frames_path and Path(datalogger.frames_path).exists(), "data_frames.csv does not exist"
    assert datalogger.hardware_path and Path(datalogger.hardware_path).exists(), "data_hardware.csv does not exist"
    assert datalogger.events_path and Path(datalogger.events_path).exists(), "data.events.jsonl does not exist"

    # Verify data_frames.csv
    with open(datalogger.frames_path, newline="") as f:
        reader = csv.DictReader(f)
        frame_rows = list(reader)
    print(f"[test] data_frames.csv has {len(frame_rows)} rows")
    assert len(frame_rows) == frame_idx, f"Expected {frame_idx} frame rows, got {len(frame_rows)}"
    first_frame = frame_rows[0]
    for key in ("frame", "source_frame", "timestamp", "perf_counter_ns", "bit_depth", "filter_gaussian"):
        assert key in first_frame, f"Missing {key} in data_frames.csv"

    # Verify data_hardware.csv
    with open(datalogger.hardware_path, newline="") as f:
        reader = csv.DictReader(f)
        hw_rows = list(reader)
    print(f"[test] data_hardware.csv has {len(hw_rows)} rows")
    # In 1 second at 100 Hz, expect between 85 and 115 rows
    assert 80 <= len(hw_rows) <= 120, f"Expected ~100 hw rows, got {len(hw_rows)}"
    first_hw = hw_rows[0]
    expected_hw_keys = [
        "perf_counter_ns", "timestamp", "source_frame",
        "pump1_pressure", "pump1_setpoint", "pump2_pressure", "pump2_setpoint",
        "stage_x", "stage_x_accel", "stage_x_speed", "stage_x_stepsize",
        "stage_y", "stage_y_accel", "stage_y_speed", "stage_y_stepsize",
        "stage_z", "stage_z_accel", "stage_z_speed", "stage_z_stepsize"
    ]
    for key in expected_hw_keys:
        assert key in first_hw, f"Missing {key} in data_hardware.csv"

    assert float(first_hw["pump1_pressure"]) == 100.123, f"Unexpected pump1_pressure: {first_hw['pump1_pressure']}"
    assert float(first_hw["stage_x"]) == 1234.0, f"Unexpected stage_x: {first_hw['stage_x']}"

    # Verify data.csv
    with open(csv_path, newline="") as f:
        reader = csv.DictReader(f)
        legacy_rows = list(reader)
    assert len(legacy_rows) == len(frame_rows), "Legacy data.csv row count mismatch"

    # Verify events
    with open(datalogger.events_path) as f:
        lines = f.readlines()
    events = [json.loads(line) for line in lines]
    assert any(e.get("name") == "test_event" for e in events), "Missing test_event in events.jsonl"
    assert any(e.get("type") == "recording_stop" for e in events), "Missing recording_stop in events.jsonl"

    # Clean up test output
    shutil.rmtree(test_dir)
    print("\nALL DECOUPLED DAQ TESTS PASSED SUCCESSFULLY!")


if __name__ == "__main__":
    run_test()
