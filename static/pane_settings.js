/* Phase 10 — per-pane settings dialogs.
 *
 * One reusable <dialog> serves every pane. A pane descriptor supplies the
 * fields, what "Apply now" does to the running app, and what config.json
 * fragment "Save startup default" writes. Adding a pane is one entry in PANES,
 * not a new dialog.
 *
 * The two buttons are deliberately separate: this is a lab instrument, so an
 * operator must be able to try a setting for one run without silently changing
 * what the next run starts from.
 *
 * Kept out of app.js on purpose — app.js is the live interaction model and a
 * wholesale rewrite of it has broken the UI before. Everything needed from
 * there arrives through init().
 */
"use strict";
(function () {
  const $ = (id) => document.getElementById(id);
  let host = null;            // { api, toast, reload, filters, trackers, stage }
  const num = (v, fallback) => (Number.isFinite(+v) ? +v : fallback);

  const PANES = {
    // A single filter, opened from that filter's own gear. Keyed "filter:<name>".
    "filter:": {
      scoped: "filter",
      resolve: (key) => host.filters().find((f) => f.name === key.slice(7)) || null,
      title: (key) => {
        const f = host.filters().find((x) => x.name === key.slice(7));
        return `${f ? f.label : key.slice(7)} filter`;
      },
      fields: (key) => {
        const f = host.filters().find((x) => x.name === key.slice(7));
        if (!f) return [];
        return f.params_schema.map((p) => ({
          id: p.key, label: p.key,
          type: p.type === "choice" ? "select" : "number",
          options: p.type === "choice" ? p.options.map((o) => [o, o]) : null,
          min: p.min, max: p.max, step: p.step, value: f.params[p.key],
        }));
      },
      apply: async (key, v) => {
        const f = host.filters().find((x) => x.name === key.slice(7));
        if (!f) throw new Error("filter no longer exists");
        const params = {};
        for (const [k, raw] of Object.entries(v)) {
          const p = f.params_schema.find((x) => x.key === k);
          params[k] = p && p.type === "choice" ? raw
            : (p && p.type === "bool" ? !!raw : num(raw, p ? p.default : raw));
        }
        await host.api("POST", "/api/filters/set", { name: f.name, enabled: f.enabled, params });
        await host.reload("filters");
      },
      patch: (key, v) => {
        const f = host.filters().find((x) => x.name === key.slice(7));
        const existing = (host.savedConfig().filters?.filters || {})[f ? f.name : ""] || {};
        return { filters: { filters: { [f.name]: { ...existing, params: { ...existing.params, ...v } } } } };
      },
    },

    filterorder: {
      title: "Filter Order",
      note: "The order the enabled filters are applied in. Also drag the list.",
      fields: (key) => [
        { id: "order", label: "Order", type: "text",
          value: host.filters().map((f) => f.name).join(" → ") },
      ],
      apply: async (key, v) => {
        const names = String(v.order).split(/→|,/).map((s) => s.trim()).filter(Boolean);
        const known = host.filters().map((f) => f.name);
        if (names.length !== known.length || names.some((n) => !known.includes(n)))
          throw new Error("order must list every filter exactly once");
        await host.api("POST", "/api/filters/order", { order: names });
        await host.reload("filters");
      },
      patch: (key, v) => ({ filters: { order: String(v.order).split(/→|,/).map((s) => s.trim()).filter(Boolean) } }),
    },

    histogram: {
      title: "Histogram",
      note: "The distribution shown is always the pre-mask frame, so the mask " +
            "does not change the very thing you are using to set it.",
      fields: (key) => [
        { id: "min", label: "Min", min: 0, max: 255, value: num(host.savedConfig().filters?.histogram_min, 0) },
        { id: "max", label: "Max", min: 0, max: 255, value: num(host.savedConfig().filters?.histogram_max, 255) },
      ],
      apply: async (key, v) => {
        status("Use the Min/Max boxes in the Histogram pane — they apply live.");
      },
      patch: (key, v) => ({ filters: { histogram_min: num(v.min, 0), histogram_max: num(v.max, 255) } }),
    },

    camera: {
      title: "Camera",
      fields: (key) => [
        { id: "exposure", label: "Exposure (ms)", min: 0.019, max: 10000, step: 0.001,
          value: num(camValue("exposure"), 0.1) },
        { id: "gain", label: "Gain (%)", min: 0, max: 100, step: 0.1,
          value: num(camValue("gain"), 0) },
        { id: "width", label: "Width", min: 64, max: 1936, step: 2, value: num(camValue("width"), 1936) },
        { id: "height", label: "Height", min: 64, max: 1216, step: 2, value: num(camValue("height"), 1216) },
        { id: "bit_depth", label: "Bit depth", type: "select", options: [[8, "8-bit"], [12, "12-bit"]],
          value: num($("cam-bitdepth") && $("cam-bitdepth").value, 8) },
      ],
      apply: async (key, v) => {
        await host.api("POST", "/api/camera/settings", v);
        for (const [id, value] of Object.entries(v)) {
          const row = document.querySelector(`.cam-row[data-setting="${id}"]`);
          if (row) { row.querySelector(".cam-num").value = value; row.querySelector(".cam-slider").value = value; }
          if (id === "bit_depth" && $("cam-bitdepth")) $("cam-bitdepth").value = value;
        }
      },
      patch: (key, v) => ({ camera: v }),
    },
    // (The old whole-chain "filters" pane is gone: each filter now has its own
    // gear, plus separate ones for Filter Order and Histogram. One dialog
    // listing every filter's parameters made it unclear which belonged to what.)

    trackers: {
      title: "Trackers",
      note: "Defaults for a new gate. Apply now writes them onto the selected tracker.",
      fields: (key) => {
        const t = host.trackers().selected;
        const gate = t ? (t.start_gate || (t.gates || [])[0] || {}) : {};
        return [
          { id: "threshold", label: "Threshold", min: 0, max: 255, value: num(gate.threshold, 128) },
          { id: "inverted", label: "Inverted", type: "check", value: !!gate.inverted },
          { id: "edge", label: "Edge", type: "select",
            options: [["rising", "rising"], ["falling", "falling"], ["both", "both"]],
            value: (t && (t.edge_trigger || (t.actions || [])[0]?.edge)) || "rising" },
        ];
      },
      apply: async (key, v) => {
        const { list, selected } = host.trackers();
        const t = list.find((x) => x.name === selected);
        if (!t) throw new Error("select a tracker first — these are defaults for a gate");
        if (t.type === "array") {
          // An array holds threshold/inverted at the top level; the server
          // copies them onto both gates in __post_init__, so anything sent
          // inside the gates is overwritten. Writing there is a silent no-op.
          t.threshold = v.threshold;
          t.inverted = !!v.inverted;
        } else {
          for (const g of (t.gates || [])) {
            if (!g) continue;
            g.threshold = v.threshold; g.inverted = !!v.inverted; g.edge_trigger = v.edge;
          }
          if (t.actions && t.actions[0]) t.actions[0].edge = v.edge;
        }
        await host.api("PUT", "/api/trackers", { trackers: list });
        await host.reload("trackers");
      },
      patch: (key, v) => ({ tracker_defaults: v }),
    },
    stage: {
      title: "Stage",
      fields: (key) => {
        // host.stage() IS the settings map ({x:{},y:{},z:{}}), not the whole
        // /api/stage payload.
        const z = host.stage().z || {};
        return [
          { id: "axis", label: "Axis", type: "select", options: [["x", "X"], ["y", "Y"], ["z", "Z"]], value: "z" },
          { id: "speed", label: "Speed", min: 1, value: num(z.speed, 1000) },
          { id: "accel", label: "Acceleration", min: 1, value: num(z.accel, 500) },
          { id: "stepsize", label: "Step size", min: 1, value: num(z.stepsize, 100) },
        ];
      },
      // Switching axis must swap the three numbers, or the dialog shows Z's
      // values next to an X label — the kind of quiet mismatch that gets a
      // micro-positioner driven with the wrong speed.
      onChange: (el) => {
        if (el.dataset.setting !== "axis") return false;
        const spec = host.stage()[el.value] || {};
        for (const k of ["speed", "accel", "stepsize"]) {
          const field = $("settings-body").querySelector(`[data-setting="${k}"]`);
          if (field && spec[k] !== undefined) field.value = spec[k];
        }
        return true;
      },
      apply: async (key, v) => {
        await host.api("POST", "/api/stage/settings",
          { axis: v.axis, speed: num(v.speed, 1000), accel: num(v.accel, 500), stepsize: num(v.stepsize, 100) });
        await host.reload("stage");
      },
      patch: (key, v) => ({ stage: { [v.axis]: { speed: num(v.speed, 1000), accel: num(v.accel, 500), step: num(v.stepsize, 100) } } }),
    },

    recording: {
      title: "Recording",
      note: "Defaults for the next recording. Apply now fills the Recording pane.",
      fields: (key) => [
        // The record button reads bit depth from the camera pane's select, so
        // this must be the same control or the two would silently disagree.
        { id: "bit_depth", label: "Bit depth", type: "select", options: [[8, "8-bit"], [12, "12-bit"]],
          value: num($("cam-bitdepth") && $("cam-bitdepth").value, 8) },
        { id: "fps", label: "Target FPS", min: 1, max: 120, value: num($("rec-fps") && $("rec-fps").value, 30) },
        // P21: the old "NVENC compress" checkbox is gone. It was a single boolean
        // standing in for the whole encoder configuration; there is now a real
        // encoder select (x264 / hevc_nvenc / ffv1, …) with its own preset, rate
        // control, CQ, GOP, B-frames, multipass and AQ. A checkbox that silently
        // did nothing because #rec-compress no longer existed was worse than
        // useless — it looked like a working control.
        { id: "save_raw", label: "Save raw too", type: "check",
          value: !!($("rec-save-raw") && $("rec-save-raw").checked) },
      ],
      apply: async (key, v) => {
        if ($("rec-fps")) $("rec-fps").value = v.fps;
        if ($("cam-bitdepth")) $("cam-bitdepth").value = v.bit_depth;
        if ($("rec-save-raw")) $("rec-save-raw").checked = !!v.save_raw;
      },
      patch: (key, v) => ({ recording: { bit_depth: num(v.bit_depth, 8), save_raw: !!v.save_raw } }),
    },
  };

  function camValue(setting) {
    const row = document.querySelector(`.cam-row[data-setting="${setting}"] .cam-num`);
    return row ? row.value : undefined;
  }
  // ── dialog plumbing ────────────────────────────────────────
  function resolve(key) {
    // "filter:gaussian" matches the "filter:" descriptor by prefix; everything
    // else is looked up by exact key.
    if (PANES[key]) return PANES[key];
    const prefix = Object.keys(PANES).find((k) => k.endsWith(":") && key.startsWith(k));
    return prefix ? PANES[prefix] : null;
  }
  function titleOf(pane, key) {
    return typeof pane.title === "function" ? pane.title(key) : pane.title;
  }

  function render(pane, key) {
    $("settings-title").textContent = titleOf(pane, key);
    const body = $("settings-body");
    body.textContent = "";
    if (pane.note) {
      const p = document.createElement("p");
      p.className = "hint subtle";
      p.textContent = pane.note;
      body.appendChild(p);
    }
    for (const f of pane.fields(key)) {
      const row = document.createElement("label");
      row.className = "settings-row";
      const text = document.createElement("span");
      text.textContent = f.label;
      row.appendChild(text);
      let input;
      if (f.type === "check") {
        input = document.createElement("input");
        input.type = "checkbox";
        input.checked = !!f.value;
      } else if (f.type === "select") {
        input = document.createElement("select");
        for (const [v, label] of f.options) {
          const opt = document.createElement("option");
          opt.value = v;
          opt.textContent = label;
          if (String(v) === String(f.value)) opt.selected = true;
          input.appendChild(opt);
        }
      } else {
        input = document.createElement("input");
        input.type = "number";
        input.value = f.value;
        if (f.min !== undefined) input.min = f.min;
        if (f.max !== undefined) input.max = f.max;
        if (f.step !== undefined) input.step = f.step;
      }
      input.dataset.setting = f.id;
      if (pane.onChange) {
        input.addEventListener("change", () => {
          if (pane.onChange(input)) status("");   // pane swapped its own values
        });
      }
      row.appendChild(input);
      body.appendChild(row);
    }
    status("");
  }

  function collect() {
    const out = {};
    for (const el of $("settings-body").querySelectorAll("[data-setting]")) {
      out[el.dataset.setting] = el.type === "checkbox" ? el.checked
        : (el.tagName === "SELECT" ? el.value : num(el.value, 0));
    }
    return out;
  }

  function status(text, cls) {
    $("settings-status").textContent = text;
    $("settings-status").className = "msg " + (cls || "");
  }

  // Both buttons report into the dialog rather than a toast: the operator needs
  // to see which of the two actions failed while the dialog is still in front
  // of them, not after it closes.
  async function run(action) {
    const key = $("settings-dialog").dataset.pane;
    const pane = resolve(key);
    if (!pane) return;
    try {
      await action(pane, collect(), key);
    } catch (e) { status(e.message, "err"); }
  }

  function open(name) {
    if (!resolve(name) || !host) return;
    const dlg = $("settings-dialog");
    dlg.dataset.pane = name;
    render(resolve(name), name);
    // Re-render in place when it is already up. close() then showModal() in the
    // same tick races the dialog's own close event, which lands afterwards and
    // shuts the freshly opened dialog again.
    if (!dlg.open) dlg.showModal();
  }

  function init(options) {
    host = options;
    document.querySelectorAll(".pane-gear[data-pane]").forEach((btn) =>
      btn.addEventListener("click", () => open(btn.dataset.pane)));
    // P12: click outside to dismiss. A <dialog> only closes on Escape or its
    // own buttons, and the backdrop is the biggest part of it on screen.
    $("settings-dialog").addEventListener("click", (e) => {
      if (e.target === $("settings-dialog")) $("settings-dialog").close();
    });
    $("settings-apply").addEventListener("click", () =>
      run((pane, v, key) => pane.apply(key, v)
        .then(() => status("Applied now — startup defaults unchanged.", "ok"))));
    $("settings-save").addEventListener("click", () =>
      run((pane, v, key) => host.api("POST", "/api/config", pane.patch(key, v))
        .then(() => status("Saved as the startup default.", "ok"))));
  }

  window.PaneSettings = { init, open, PANES };
})();
