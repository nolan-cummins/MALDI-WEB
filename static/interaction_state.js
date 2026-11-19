/* Explicit stream-interaction states and pure drawing/threshold rules.
   UMD so the same contract runs in the browser and in Node unit tests. */
(function(root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.InteractionState = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function() {
  const STATES = Object.freeze({
    IDLE: "idle",
    GATE_DRAW: "gate-draw",
    ROI_DRAW: "roi-draw",
    PAN: "pan",
    THRESHOLD_DRAG: "threshold-drag",
    MEASURE: "measure",
  });

  // A drag/draw always returns to idle; switching straight between two
  // different draw states is not allowed (must cancel first).
  const ALLOWED = {
    [STATES.IDLE]: new Set([STATES.GATE_DRAW, STATES.ROI_DRAW, STATES.PAN, STATES.THRESHOLD_DRAG, STATES.MEASURE]),
    [STATES.MEASURE]: new Set([STATES.IDLE]),
    [STATES.GATE_DRAW]: new Set([STATES.IDLE]),
    [STATES.ROI_DRAW]: new Set([STATES.IDLE]),
    [STATES.PAN]: new Set([STATES.IDLE]),
    [STATES.THRESHOLD_DRAG]: new Set([STATES.IDLE]),
  };

  /* The app uses null/undefined for "no interaction"; normalize to IDLE so
     callers can pass either representation. */
  function normalize(state) {
    return state == null ? STATES.IDLE : state;
  }

  function canTransition(from, to) {
    const current = normalize(from);
    const target = normalize(to);
    if (current === target) return true;
    const targets = ALLOWED[current];
    return Boolean(targets && targets.has(target));
  }

  function isDrawing(state) {
    const current = normalize(state);
    return current === STATES.GATE_DRAW || current === STATES.ROI_DRAW;
  }

  function lineLength(a, b) {
    return Math.hypot(b[0] - a[0], b[1] - a[1]);
  }

  /* Gate lines below the minimum length are rejected so a stray double click
     cannot create a degenerate gate that never intersects the channel. */
  function isValidGateLine(a, b, minLength) {
    return Array.isArray(a) && Array.isArray(b) && lineLength(a, b) >= minLength;
  }

  function rectBounds(a, b) {
    return [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[0], b[0]), Math.max(a[1], b[1])];
  }

  function isValidRect(bounds, minWidth, minHeight) {
    return Array.isArray(bounds) && (bounds[2] - bounds[0]) >= minWidth && (bounds[3] - bounds[1]) >= minHeight;
  }

  /* Plot <-> value mapping for the draggable threshold line. */
  function thresholdFromY(y, height, maxValue) {
    if (!(height > 0)) return 0;
    const ratio = 1 - y / height;
    return Math.max(0, Math.min(maxValue, Math.round(ratio * maxValue)));
  }

  function yForThreshold(value, height, maxValue) {
    if (!(maxValue > 0)) return height;
    return height - (Math.max(0, Math.min(maxValue, value)) / maxValue) * height;
  }

  /* Threshold lives on the gate for line trackers and on the tracker (plus
     both gates) for array trackers, so persistence stays in one place. */
  function applyThreshold(tracker, value) {
    if (!tracker) return false;
    const v = Number(value);
    if (!Number.isFinite(v)) return false;
    if (Array.isArray(tracker.gates) && tracker.gates.length) {
      tracker.gates[0].threshold = v;
      return true;
    }
    if (tracker.start_gate || tracker.end_gate) {
      tracker.threshold = v;
      if (tracker.start_gate) tracker.start_gate.threshold = v;
      if (tracker.end_gate) tracker.end_gate.threshold = v;
      return true;
    }
    if (typeof tracker.threshold === "number") { tracker.threshold = v; return true; }
    return false;
  }

  /* An edge is the intensity crossing the threshold, not the peak that follows
     it, so the marker belongs at the intersection of the trace and the
     threshold line. The crossing is linearly interpolated between the sample
     before the transition and the transition sample itself. */
  function crossingX(history, index, threshold) {
    if (!Array.isArray(history) || index < 0 || index >= history.length) return null;
    const current = Number(history[index]);
    if (!Number.isFinite(current)) return null;
    if (index === 0) return 0;
    const previous = Number(history[index - 1]);
    const level = Number(threshold);
    if (!Number.isFinite(previous) || !Number.isFinite(level)) return index;
    const delta = current - previous;
    // Flat segment, or a hysteresis jump that crossed the threshold between
    // samples: there is no visible intersection, so pin to the sample itself.
    if (!Number.isFinite(delta) || delta === 0) return index;
    const ratio = Math.max(0, Math.min(1, (level - previous) / delta));
    return index - 1 + ratio;
  }

  return { STATES, normalize, canTransition, isDrawing, lineLength, isValidGateLine, rectBounds,
           isValidRect, thresholdFromY, yForThreshold, applyThreshold, crossingX };
});
