#!/usr/bin/env python3
"""P3 explicit interaction-state, drawing, and threshold checks."""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
app = (ROOT / "static/app.js").read_text()
index = (ROOT / "static/index.html").read_text()

# Contract: the pure module is loaded before app.js and the app uses it.
assert index.index("interaction_state.js") < index.index('src="/static/app.js"'), \
    "interaction_state.js must load before app.js"
assert "const InteractionState = window.InteractionState;" in app, "app must bind the interaction module"
assert "function setInteractionState(next)" in app, "single interaction state setter is required"

# Contract: gate/ROI drawing and threshold drag route through the module rules.
assert "InteractionState.isValidGateLine(" in app, "gate drawing must enforce minimum length"
assert "InteractionState.rectBounds(" in app and "InteractionState.isValidRect(" in app, \
    "histogram ROI must use normalized/validated bounds"
assert "InteractionState.thresholdFromY(" in app, "threshold drag must use the shared value mapping"
assert "InteractionState.yForThreshold(" in app, "threshold line must use the shared value mapping"
assert "InteractionState.applyThreshold(" in app, "threshold persistence must use the shared rule"
assert "InteractionState.crossingX(" in app, "edge markers must use the shared crossing rule"
assert "ctx.arc(x, ty," in app, \
    "edge markers must sit on the threshold line, not on the post-edge peak"
assert "t.gates[0].threshold = +$(\"trk-thresh\").value" not in app, \
    "inline gate-only threshold writes are not allowed"

# Contract: pan joins the same state machine, and Escape/selection stay intact.
assert "setInteractionState(ISTATE.PAN)" in app, "pan must join the interaction state machine"
assert "if (drawMode === ISTATE.PAN) setInteractionState(null);" in app, "pan must return to idle"
assert 'if (e.key === "Escape") exitDrawMode();' in app, "Escape must cancel drawing"
assert "openTracker(g.t.name); return;" in app, "clicking a gate selects the tracker only"

# Regression guard: the app must never pass raw string literals to the state
# machine. The states are "gate-draw"/"roi-draw"/"threshold-drag", so a literal
# like "gate" silently fails canTransition() and disables the whole interaction.
import re
literal_calls = re.findall(r'setInteractionState\(\s*"([a-z\-]+)"', app)
assert not literal_calls, f"state machine must use ISTATE constants, not literals: {literal_calls}"
assert "const ISTATE = InteractionState.STATES;" in app, "app must bind the state constants"
for constant in ("ISTATE.GATE_DRAW", "ISTATE.ROI_DRAW", "ISTATE.THRESHOLD_DRAG", "ISTATE.PAN"):
    assert constant in app, f"{constant} must be used by the interaction handlers"

script = r"""
const assert = require('assert');
const I = require('./static/interaction_state.js');
const S = I.STATES;

// Explicit states: draws and drags start from idle and always return to idle.
assert.ok(I.canTransition(null, S.GATE_DRAW));
assert.ok(I.canTransition(null, S.ROI_DRAW));
assert.ok(I.canTransition(null, S.PAN));
assert.ok(I.canTransition(null, S.THRESHOLD_DRAG));
assert.ok(I.canTransition(S.GATE_DRAW, null));
assert.ok(I.canTransition(S.ROI_DRAW, null));
assert.ok(I.canTransition(S.PAN, null));
assert.ok(I.canTransition(S.THRESHOLD_DRAG, null));
// Switching straight between two different interactions is rejected.
assert.strictEqual(I.canTransition(S.GATE_DRAW, S.ROI_DRAW), false);
assert.strictEqual(I.canTransition(S.ROI_DRAW, S.PAN), false);
assert.strictEqual(I.canTransition(S.THRESHOLD_DRAG, S.GATE_DRAW), false);
assert.ok(I.canTransition(S.IDLE, S.IDLE), 'staying idle is allowed');
assert.ok(I.isDrawing(S.GATE_DRAW) && I.isDrawing(S.ROI_DRAW));
assert.ok(!I.isDrawing(S.IDLE) && !I.isDrawing(S.PAN) && !I.isDrawing(S.THRESHOLD_DRAG));

// Gate minimum length rejects a stray double click but accepts a real gate.
assert.strictEqual(I.lineLength([0, 0], [0, 0]), 0);
assert.strictEqual(I.isValidGateLine([10, 10], [10, 10], 8), false);
assert.strictEqual(I.isValidGateLine([10, 10], [13, 14], 8), false);
assert.strictEqual(I.isValidGateLine([10, 10], [10, 40], 8), true);
assert.strictEqual(I.isValidGateLine(null, [1, 2], 8), false);

// Rectangle normalization is corner-order independent.
assert.deepStrictEqual(I.rectBounds([900, 700], [100, 200]), [100, 200, 900, 700]);
assert.deepStrictEqual(I.rectBounds([100, 200], [900, 700]), [100, 200, 900, 700]);
assert.ok(I.isValidRect([100, 200, 900, 700], 16, 16));
assert.strictEqual(I.isValidRect([100, 200, 103, 204], 16, 16), false,
  'a stray few-pixel click-drag must not overwrite a good ROI');
assert.strictEqual(I.isValidRect([100, 200, 116, 216], 16, 16), true,
  'a thin but 16px-tall ROI is still valid');
assert.strictEqual(I.isValidRect([100, 200, 900, 215], 16, 16), false,
  'narrow width is rejected');
assert.strictEqual(I.isValidRect([100, 200, 900, 700], 16, 16), true);

// Threshold mapping round-trips across the full plot height and clamps.
assert.strictEqual(I.thresholdFromY(0, 100, 255), 255);
assert.strictEqual(I.thresholdFromY(100, 100, 255), 0);
assert.strictEqual(I.thresholdFromY(-50, 100, 255), 255);
assert.strictEqual(I.thresholdFromY(500, 100, 255), 0);
assert.strictEqual(I.thresholdFromY(50, 0, 255), 0, 'degenerate height is safe');
for (const v of [0, 64, 128, 200, 255]) {
  const y = I.yForThreshold(v, 100, 255);
  assert.strictEqual(I.thresholdFromY(y, 100, 255), v, 'round trip ' + v);
}
assert.strictEqual(I.yForThreshold(128, 100, 0), 100, 'degenerate max is safe');

// The edge marker belongs at the threshold intersection, interpolated between
// the sample before the transition and the transition sample.
const cross = [10, 40, 90, 200, 240, 210, 150, 60, 30];
// rising at index 3: 90 -> 200 crosses 128 at ratio 38/110 => x = 2.3454...
const rise = I.crossingX(cross, 3, 128);
assert.ok(Math.abs(rise - (2 + 38 / 110)) < 1e-9, 'rising crossing is interpolated');
// the marker must be the crossing, not the sample that produced the edge
assert.notStrictEqual(rise, 3, 'marker is not pinned to the transition sample');
// falling at index 7: 150 -> 60 crosses 128 at ratio 0.444 => x = 6.444
const fall = I.crossingX(cross, 7, 128);
assert.ok(Math.abs(fall - (6 + 22 / 90)) < 1e-9, 'falling crossing is interpolated');
// A first sample has nothing to interpolate against.
assert.strictEqual(I.crossingX(cross, 0, 128), 0);
// A flat segment has no visible intersection, so the marker stays on the sample.
assert.strictEqual(I.crossingX([50, 50, 50], 2, 128), 2);
// Hysteresis can jump past the level between samples; the marker is clamped to
// the segment rather than being thrown far off the trace.
assert.ok(Math.abs(I.crossingX([0, 255], 1, 128) - 128 / 255) < 1e-9, 'rising jump is interpolated');
// A level outside the segment clamps to the nearest end of that segment, so a
// hysteresis edge that jumped clean past the level still marks the transition.
assert.strictEqual(I.crossingX([255, 0], 1, -50), 1, 'level below a falling segment clamps forward');
assert.strictEqual(I.crossingX([0, 255], 1, 1000), 1, 'level above a rising segment clamps forward');
assert.strictEqual(I.crossingX([0, 255], 1, -50), 0, 'level below a rising segment clamps back');
assert.strictEqual(I.crossingX([255, 0], 1, 1000), 0, 'level above a falling segment clamps back');
// Defensive cases.
assert.strictEqual(I.crossingX(cross, 99, 128), null, 'out-of-range index');
assert.strictEqual(I.crossingX(cross, -1, 128), null, 'negative index');
assert.strictEqual(I.crossingX(null, 1, 128), null, 'missing history');
assert.strictEqual(I.crossingX(cross, 1, NaN), 1, 'non-finite threshold is safe');

// Threshold persistence covers line and array tracker shapes.
const line = { name: 'C1', gates: [{ threshold: 100 }] };
assert.ok(I.applyThreshold(line, 42));
assert.strictEqual(line.gates[0].threshold, 42);
const arr = { name: 'A1', start_gate: { threshold: 1 }, end_gate: { threshold: 1 } };
assert.ok(I.applyThreshold(arr, 77));
assert.strictEqual(arr.threshold, 77);
assert.strictEqual(arr.start_gate.threshold, 77);
assert.strictEqual(arr.end_gate.threshold, 77);
assert.strictEqual(I.applyThreshold(null, 5), false);
assert.strictEqual(I.applyThreshold({}, 5), false);
assert.strictEqual(I.applyThreshold(line, 'abc'), false);
console.log('phase3-interaction-unit-ok');
"""

result = subprocess.run(["node", "-e", script], cwd=ROOT, text=True, capture_output=True)
if result.returncode:
    print(result.stdout, result.stderr)
    raise SystemExit(result.returncode)
print(result.stdout.strip())
print("phase3-interaction-check-ok")
