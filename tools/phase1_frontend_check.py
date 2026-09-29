#!/usr/bin/env python3
"""Phase 1 contract check for the restored known-good frontend."""
from __future__ import annotations
import json
import sys
import urllib.request

import numpy as np

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))
from app.commands import execute_hardware_command
from app.state import state
from app.trackers import ChannelTracker, LineGate, TrackerAction


def check_tracker_history():
    tracker = ChannelTracker.from_dict({
        "name": "edge-check", "gates": [{"point_a": [1, 1], "point_b": [1, 8], "threshold": 100, "hysteresis": 0}],
        "actions": [{"target": "script", "command": "x", "edge": "rising", "enabled": True}],
    })
    assert tracker.evaluate(np.zeros((10, 10), np.uint8), timestamp=0).edge_event is None
    assert tracker.evaluate(np.full((10, 10), 200, np.uint8), timestamp=.01).edge_event == "rising"
    assert tracker.evaluate(np.zeros((10, 10), np.uint8), timestamp=.02).edge_event == "falling"
    # rise/fall counters were removed from the UI spec; the edge stream is the contract.
    assert tracker.telemetry()["last_edge"] == "falling"
    assert "hysteresis" not in tracker.as_dict()["gates"][0]
    tracker.reset_state()
    assert tracker.telemetry()["last_edge"] is None
    print("ok: edge stream exposed, hysteresis absent from persisted gate")


def check_stage_desired_state():
    state.stage_desired_x = state.stage_desired_y = state.stage_desired_z = 0.0
    execute_hardware_command({"move_rel": {"axis": "x", "distance": 25}}, None, None)
    execute_hardware_command({"move_rel": {"axis": "y", "distance": -10}}, None, None)
    execute_hardware_command({"move_abs": {"axis": "z", "distance": 50}}, None, None)
    assert (state.stage_desired_x, state.stage_desired_y, state.stage_desired_z) == (25.0, -10.0, 50.0)
    print("ok: desired stage state updates without hardware")

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"


def get(path: str):
    with urllib.request.urlopen(BASE + path, timeout=10) as response:
        return response.status, response.read()


def check_phase12_frontend_contract():
    status, html = get("/")
    assert status == 200 and b"static/app.js" in html
    assert b'id="trk-window"' in html and b'id="trk-window-value"' in html
    assert b"Gate A" not in html
    status, js = get("/static/app.js")
    assert status == 200
    for marker in (b"trackerPulses", b"TRACKER_FLASH_MS = 50",
                   b"performance.now() - pulse.started",
                   b'data-stage-actual="${ax}"', b'readonly tabindex="-1"',
                   b"openTracker(g.t.name)"):
        assert marker in js, f"P1.2 marker missing: {marker!r}"
    print("ok: P1.2 flash/window/selection/readonly contracts")


def main() -> None:
    check_tracker_history()
    check_stage_desired_state()
    check_phase12_frontend_contract()
    status, html = get("/")
    assert status == 200 and b"static/app.js" in html, "frontend shell did not load"
    status, js = get("/static/app.js")
    assert status == 200 and b"drawMode" in js and b"trkHistory" in js, "interaction code missing"
    assert b"connectTrackers" in js and b"/ws/trackers" in js, "tracker telemetry path missing"
    assert b"stage_desired" in js or b"Desired" in js, "desired stage state missing"
    status, css = get("/static/style.css")
    assert status == 200 and b"#draw-canvas" in css, "canvas styling missing"
    status, state = get("/api/state")
    assert status == 200 and "devices" in json.loads(state), "state contract missing"
    for path in ("/api/trackers", "/api/filters", "/api/scripts", "/api/stage"):
        status, body = get(path)
        assert status == 200, f"{path} failed"
        assert body, f"{path} returned empty response"
    print("phase1-frontend-contract-ok")


if __name__ == "__main__":
    main()
