"use strict";
(function() {
  window.addEventListener("error", e =>
    console.error("BOOT-ERROR:", e.message, "line", e.lineno));
  const $ = (id) => document.getElementById(id);
  const els = {
    simBadge: $("sim-badge"), recBadge: $("rec-indicator"),
    fpsVal: $("fps-val"), droppedVal: $("dropped-val"),
    deviceStatus: $("device-status"), errorBanner: $("error-banner"),
    recordStatus: $("record-status"),
    btnRecord: $("btn-record"), btnStopRecord: $("btn-stop-record"),
    pumpControls: $("pump-controls"), stageControls: $("stage-controls"),
    ovFps: $("ov-fps"), ovRec: $("ov-rec"), ovElapsed: $("ov-elapsed"),
    camDevice: $("cam-device"), camStatus: $("cam-status"),
    recLocation: $("rec-location"), recFps: $("rec-fps"),
    scriptsList: $("scripts-list"), scriptName: $("script-name"),
    scriptEditor: $("script-editor"), scriptMsg: $("script-msg"),
    scriptStatus: $("script-status"),
    filterOrderUl: $("filter-order"), filterCards: $("filter-cards"),
    drawCanvas: $("draw-canvas"), histCanvas: $("hist-canvas"),
    trackersList: $("trackers-list"), trackerEmpty: $("tracker-editor-empty"),
    trackerEditor: $("tracker-editor"), trkHistory: $("trk-history"),
    configEditor: $("config-editor"), configStatus: $("config-status"),
  };

  let ws = null, reconnectTimer = null, lastError = "";
  let stageStep = 100;
  let pumpRanges = [];
  let filterOrder = [], filterAvail = [];
  let trackersCache = [], selectedTracker = null;
  let recStartedAt = null;

  // ── P5: toasts (replace alert) ────────────────────────────
  function toast(text, cls) {
    const holder = $("toast-holder");
    const t = document.createElement("div");
    t.className = "toast " + (cls || "");
    t.textContent = text;
    holder.appendChild(t);
    setTimeout(() => t.remove(), 4000);
  }

  async function api(method, url, body) {
    const opts = { method, headers: { "Content-Type": "application/json" } };
    if (body !== undefined) opts.body = JSON.stringify(body);
    const r = await fetch(url, opts);
    if (!r.ok) {
      let detail = `${r.status}`;
      try { detail = (await r.json()).detail || detail; } catch (e) {}
      throw new Error(detail);
    }
    return r.json();
  }
  function setMsg(el, text, cls) { el.textContent = text; el.className = "msg " + (cls || ""); }
  function wsSend(obj) { if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(obj)); }

  document.querySelectorAll(".tab").forEach(btn => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab, .tab-page").forEach(x => x.classList.remove("active"));
      btn.classList.add("active");
      $(`tab-${btn.dataset.tab}`).classList.add("active");
      if (btn.dataset.tab === "scripts") loadScripts();
      if (btn.dataset.tab === "config") loadConfig();
    });
  });

  // ── right-column mini tabs (Camera | Filters | Trackers | ... ) ──
  document.querySelectorAll(".mini-tab").forEach(btn => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".mini-tab, .mini-pane").forEach(x => x.classList.remove("active"));
      btn.classList.add("active");
      document.querySelector(`.mini-pane[data-pane="${btn.dataset.pane}"]`).classList.add("active");
      if (btn.dataset.pane === "filters") { loadFilters(); }
      if (btn.dataset.pane === "trackers") { loadTrackers(); }
    });
  });

  function connect() {
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/ws`);
    ws.onclose = () => { clearTimeout(reconnectTimer); reconnectTimer = setTimeout(connect, 2000); };
    ws.onmessage = (ev) => {
      if (ev.data instanceof Blob) return;
      try { updateUI(JSON.parse(ev.data)); } catch (e) {}
    };
  }

  function updateUI(st) {
    frameDims.w = st.frame_w || 0;
    frameDims.h = st.frame_h || 0;
    els.simBadge.style.display = st.sim ? "inline" : "none";
    els.fpsVal.textContent = st.fps;
    els.droppedVal.textContent = st.frames_dropped;
    els.ovFps.textContent = `FPS: ${st.fps}`;
    els.recBadge.style.display = st.recording ? "inline" : "none";
    els.ovRec.style.display = st.recording ? "inline-block" : "none";
    els.btnRecord.disabled = st.recording;
    els.btnStopRecord.disabled = !st.recording;
    if (st.recording) {
      els.btnRecord.classList.add("btn-rec-active");
      if (recStartedAt === null) recStartedAt = Date.now();
      const s = (Date.now() - recStartedAt) / 1000;
      els.ovElapsed.style.display = "inline";
      els.ovElapsed.textContent = `Elapsed: ${s.toFixed(2)}s`;
      els.recordStatus.textContent = `${Math.round(st.record_progress)} frames`;
    } else {
      els.btnRecord.classList.remove("btn-rec-active");
      recStartedAt = null;
      els.ovElapsed.style.display = "none";
      els.recordStatus.textContent = "";
    }
    renderChips(st.devices, st.watchdog || {});
    if (st.last_error !== lastError) {
      lastError = st.last_error;
      els.errorBanner.textContent = lastError;
      els.errorBanner.style.display = lastError ? "block" : "none";
    }
    if ($("tab-control").classList.contains("active")) {
      renderPumps(st.pump_pressures, st.pump_setpoints);
      renderStage(st.stage);
    }
  }

  const WARN_STATES = ["degraded", "unresponsive", "recovering"];
  function renderChips(devices, wd) {
    let html = "";
    for (const [name, status] of Object.entries(devices)) {
      const wdState = (wd[name] || {}).state || "";
      let cls = "chip-err";
      if (wdState && wdState !== "healthy") cls = WARN_STATES.includes(wdState) ? "chip-warn" : "chip-err";
      else if (status === "streaming" || status === "connected") cls = "chip-ok";
      else if (status === "sim" || status === "connecting") cls = "chip-warn";
      else if (status === "fallback-sim") cls = "chip-warn";
      html += `<span class="device-chip ${cls}">${name}: ${status}</span>`;
    }
    els.deviceStatus.innerHTML = html;
  }
// ── pumps / camera (Qt control view) ─────────────────────
  async function refreshPumpRanges() {
    try {
      const d = await api("GET", "/api/pumps");
      pumpRanges = d.ranges || [];
    } catch (e) {}
  }

  let pumpsBuilt = false;
  function renderPumps(pressures, setpoints) {
    if (!pressures || !pressures.length) {
      els.pumpControls.innerHTML = "<span class='subtle'>No pumps</span>";
      return;
    }
    // Build controls ONCE; per-tick update only live values so dragging works.
    if (!pumpsBuilt) {
      let html = "";
      for (let i = 0; i < pressures.length; i++) {
        const range = pumpRanges[i] || [0, 1000];
        html += `<div class="pump-head"><strong>Push ${i + 1}</strong>
          <span class="pump-current" data-idx="${i}">0.00 mBar</span></div>
        <div class="pump-row">
          <label>Setpoint <span class="subtle">(mBar)</span></label>
          <input type="range" min="${range[0]}" max="${range[1]}" value="0" data-idx="${i}" class="pump-slider">
          <input type="number" min="${range[0]}" max="${range[1]}" value="0" data-idx="${i}" class="pump-num">
          <button class="btn btn-sm pump-zero" data-idx="${i}" title="Zero">0</button>
        </div>`;
      }
      els.pumpControls.innerHTML = html;
      els.pumpControls.querySelectorAll(".pump-slider").forEach(sl =>
        sl.addEventListener("input", () => {
          const num = els.pumpControls.querySelector(`.pump-num[data-idx="${sl.dataset.idx}"]`);
          if (num) num.value = sl.value;
          wsSend({ command: "set_pressure", idx: +sl.dataset.idx, value: +sl.value });
        }));
      els.pumpControls.querySelectorAll(".pump-num").forEach(num =>
        num.addEventListener("change", () => {
          const sl = els.pumpControls.querySelector(`.pump-slider[data-idx="${num.dataset.idx}"]`);
          if (sl) sl.value = num.value;
          wsSend({ command: "set_pressure", idx: +num.dataset.idx, value: +num.value });
        }));
      els.pumpControls.querySelectorAll(".pump-zero").forEach(b =>
        b.addEventListener("click", () => wsSend({ command: "zero_pump", idx: +b.dataset.idx })));
      pumpsBuilt = true;
    }
    for (let i = 0; i < pressures.length; i++) {
      const sp = (setpoints && setpoints[i] != null) ? setpoints[i] : 0;
      const cur = els.pumpControls.querySelector(`.pump-current[data-idx="${i}"]`);
      if (cur) cur.textContent = `${pressures[i].toFixed(2)} mBar`;
      const num = els.pumpControls.querySelector(`.pump-num[data-idx="${i}"]`);
      const sl = els.pumpControls.querySelector(`.pump-slider[data-idx="${i}"]`);
      // don't stomp a control the user is editing or has changed without feedback yet
      if (num && document.activeElement !== num && +num.value !== sp) num.value = sp.toFixed(0);
      if (sl && document.activeElement !== sl && +sl.value !== sp) sl.value = sp;
    }
  }

  // Camera Controls: slider ↔ number sync + Apply
  document.querySelectorAll(".cam-row").forEach(row => {
    const slider = row.querySelector(".cam-slider"), num = row.querySelector(".cam-num");
    if (!slider || !num) return;  // non-slider rows (bit depth, restart)
    slider.addEventListener("input", () => { num.value = slider.value; });
    num.addEventListener("change", () => { slider.value = num.value; });
    row.querySelector(".cam-apply").addEventListener("click", async () => {
      const setting = row.dataset.setting;
      try {
        await api("POST", "/api/camera/settings", { [setting]: +num.value });
        setMsg(els.camStatus, `${setting} = ${num.value} applied`, "ok");
        setTimeout(() => setMsg(els.camStatus, ""), 2500);
      } catch (e) {
        setMsg(els.camStatus, e.message, "err");
        toast(`Camera ${setting}: ${e.message}`, "err");
      }
    });
  });

  async function loadCameraInfo() {
    try {
      const d = await api("GET", "/api/camera/info");
      els.camDevice.textContent = `— ${d.device}`;
      const vals = { exposure: d.exposure, gain: d.gain };
      document.querySelectorAll(".cam-row").forEach(row => {
        const s = row.dataset.setting;
        if (vals[s] != null) {
          row.querySelector(".cam-slider").value = vals[s];
          row.querySelector(".cam-num").value = vals[s];
        }
      });
    } catch (e) {}
  }

// ── stage (Qt control view) ──────────────────────────────
  function renderStage(stage) {
    if (!stage) return;
    let html = "";
    for (const ax of ["x", "y", "z"]) {
      html += `<div class="stage-axis" data-ax="${ax}">
        <div class="stage-head">
          <span class="ax-name">${ax.toUpperCase()}</span>
          <span class="stage-pos">${(stage[ax] ?? 0).toFixed(2)} µm</span>
          <div class="stage-btns">
            <button class="btn btn-sm" data-ax="${ax}" data-d="-${stageStep}">−</button>
            <button class="btn btn-sm" data-ax="${ax}" data-d="${stageStep}">+</button>
            <button class="btn btn-sm" data-ax="${ax}" data-moveto="1">MoveTo</button>
            <button class="btn btn-sm" data-ax="${ax}" data-zero="1" title="Zero ${ax.toUpperCase()}">Zero</button>
          </div>
        </div>
        <div class="stage-sub">
          Step <input type="number" class="st-step" value="${stageStep}">
          Target <input type="number" class="st-target" placeholder="µm">
          Speed <input type="number" class="st-speed" value="1000">
          Accel <input type="number" class="st-accel" value="500">
          <button class="btn btn-sm st-apply" data-ax="${ax}">Apply</button>
        </div>
      </div>`;
    }
    html += `<div id="stage-foot"><span class="subtle">Per-axis Zero buttons above · keys: W/A/S/D · Space/Shift (z)</span></div>`;
    els.stageControls.innerHTML = html;
    els.stageControls.querySelectorAll("[data-d]").forEach(b =>
      b.addEventListener("click", () => wsSend({ command: "move_rel", axis: b.dataset.ax, delta: +b.dataset.d })));
    els.stageControls.querySelectorAll("[data-zero]").forEach(b =>
      b.addEventListener("click", () => wsSend({ command: "stage_zero", axis: b.dataset.ax })));
    els.stageControls.querySelectorAll("[data-moveto]").forEach(b =>
      b.addEventListener("click", () => {
        const axis = b.dataset.ax;
        const wrap = els.stageControls.querySelector(`.stage-axis[data-ax="${axis}"]`);
        const target = wrap.querySelector(".st-target").value;
        if (target === "") return;
        api("POST", `/api/stage/move_abs?axis=${axis}&value=${+target}`)
          .catch(e => toast(`Stage move: ${e.message}`, "err"));
      }));
    els.stageControls.querySelectorAll(".st-apply").forEach(b =>
      b.addEventListener("click", async () => {
        const axis = b.dataset.ax;
        const wrap = els.stageControls.querySelector(`.stage-axis[data-ax="${axis}"]`);
        const body = { axis,
          speed: +wrap.querySelector(".st-speed").value || undefined,
          accel: +wrap.querySelector(".st-accel").value || undefined,
          stepsize: +wrap.querySelector(".st-step").value || undefined };
        try {
          await api("POST", "/api/stage/settings", body);
          if (body.stepsize) stageStep = body.stepsize;
          toast(`Stage ${axis.toUpperCase()} settings applied`, "ok");
        } catch (e) { toast(`Stage settings: ${e.message}`, "err"); }
      }));
  }

  async function loadStageSettings() {
    try {
      const d = await api("GET", "/api/stage");
      const s = d.settings || {};
      for (const ax of ["x", "y", "z"]) {
        const wrap = els.stageControls.querySelector(`.stage-axis[data-ax="${ax}"]`);
        if (!wrap || !s[ax]) continue;
        wrap.querySelector(".st-speed").value = s[ax].speed ?? 1000;
        wrap.querySelector(".st-accel").value = s[ax].accel ?? 500;
        if (s[ax].stepsize) { wrap.querySelector(".st-step").value = s[ax].stepsize; stageStep = s[ax].stepsize; }
      }
    } catch (e) {}
  }

  // ── recording (Qt: save location + target FPS) ───────────
  els.btnRecord.addEventListener("click", async () => {
    try {
      const body = { target_fps: +els.recFps.value || 30,
                     compress: $("rec-compress").checked,
                     bit_depth: +($("cam-bitdepth").value || 8) };
      if (els.recLocation.value.trim()) body.save_location = els.recLocation.value.trim();
      const r = await api("POST", "/api/record/start", body);
      toast(`Recording to ${r.path.split("/").pop()}`, "ok");
    } catch (e) { toast(`Record: ${e.message}`, "err"); }
  });
  els.btnStopRecord.addEventListener("click", async () => {
    try {
      const r = await api("POST", "/api/record/stop", {});
      els.recordStatus.textContent = `saved ${r.frames} frames`;
      toast(`Saved ${r.frames} frames`, "ok");
    } catch (e) { toast(`Stop: ${e.message}`, "err"); }
  });

  // ── scripts ──────────────────────────────────────────────
  async function loadScripts() {
    try {
      const d = await api("GET", "/api/scripts");
      els.scriptsList.innerHTML = d.scripts.map(s =>
        `<li class="pane-item" data-name="${s.name}">${s.name}</li>`).join("") || "<li class='pane-item'>none</li>";
      els.scriptsList.querySelectorAll(".pane-item").forEach(li =>
        li.addEventListener("click", () => openScript(li.dataset.name)));
    } catch (e) { setMsg(els.scriptMsg, e.message, "err"); }
  }

  async function openScript(name) {
    els.scriptsList.querySelectorAll(".pane-item").forEach(x =>
      x.classList.toggle("selected", x.dataset.name === name));
    try {
      const d = await api("GET", `/api/scripts/${name}`);
      els.scriptName.value = name;
      els.scriptEditor.value = JSON.stringify(d.script, null, 2);
      setMsg(els.scriptMsg, "");
    } catch (e) { setMsg(els.scriptMsg, e.message, "err"); }
  }

  $("btn-new-script").addEventListener("click", () => {
    els.scriptsList.querySelectorAll(".selected").forEach(x => x.classList.remove("selected"));
    els.scriptName.value = "";
    els.scriptEditor.value = "[]";
    setMsg(els.scriptMsg, "New script — set a name and Save");
  });

  $("btn-script-save").addEventListener("click", async () => {
    const name = els.scriptName.value.trim();
    if (!name) return setMsg(els.scriptMsg, "Name required", "err");
    try { JSON.parse(els.scriptEditor.value); }
    catch (e) { return setMsg(els.scriptMsg, `Invalid JSON: ${e.message}`, "err"); }
    try {
      await api("PUT", `/api/scripts/${name}`, { commands: JSON.parse(els.scriptEditor.value) });
      setMsg(els.scriptMsg, "Saved", "ok");
      loadScripts();
    } catch (e) { setMsg(els.scriptMsg, e.message, "err"); }
  });

  $("btn-script-run").addEventListener("click", async () => {
    const name = els.scriptName.value.trim();
    if (!name) return setMsg(els.scriptStatus, "No script selected", "err");
    try {
      await api("POST", `/api/scripts/${name}/run`);
      setMsg(els.scriptStatus, `Running ${name}...`, "ok");
      setTimeout(() => setMsg(els.scriptStatus, ""), 3000);
    } catch (e) { setMsg(els.scriptStatus, e.message, "err"); }
  });

  $("btn-script-stop").addEventListener("click", async () => {
    await api("POST", "/api/scripts/stop");
    setMsg(els.scriptStatus, "Stopped", "ok");
  });

  $("btn-script-delete").addEventListener("click", async () => {
    const name = els.scriptName.value.trim();
    if (!name || !confirm(`Delete ${name}?`)) return;
    try {
      await api("DELETE", `/api/scripts/${name}`);
      els.scriptName.value = ""; els.scriptEditor.value = "";
      loadScripts();
    } catch (e) { setMsg(els.scriptMsg, e.message, "err"); }
  });
// ── filters (Qt parity: schema cards + drag-drop order) ──
  let filterDefs = [];
  async function loadFilters() {
    try {
      const d = await api("GET", "/api/filters");
      filterDefs = d.filters;
      filterOrder = d.order;
      renderFilters();
    } catch (e) { console.warn(e); }
  }

  function paramInput(f, p) {
    const v = f.params[p.key];
    if (p.type === "bool")
      return `<label class="fparam"><input type="checkbox" data-f="${f.name}" data-p="${p.key}" ${v ? "checked" : ""}/> ${p.key}</label>`;
    if (p.type === "choice")
      return `<label class="fparam">${p.key} <select data-f="${f.name}" data-p="${p.key}">` +
        p.options.map(o => `<option ${o === v ? "selected" : ""}>${o}</option>`).join("") + "</select></label>";
    return `<label class="fparam">${p.key} <input type="number" data-f="${f.name}" data-p="${p.key}"
      min="${p.min}" max="${p.max}" step="${p.step}" value="${v}" style="width:70px"></label>`;
  }

  function renderFilters() {
    // Filter cards (enable + params)
    els.filterCards.innerHTML = filterDefs.map(f => `<div class="filter-card ${f.enabled ? "fc-on" : "fc-off"}" data-name="${f.name}">
      <label class="fc-head"><input type="checkbox" class="fc-enable" data-f="${f.name}" ${f.enabled ? "checked" : ""}/>
        <strong>${f.label}</strong><span class="fc-state">${f.enabled ? "ON" : "OFF"}</span></label>
      <div class="fc-params">${f.params_schema.map(p => paramInput(f, p)).join("")}</div>
    </div>`).join("");
    // Drag-drop order list
    els.filterOrderUl.innerHTML = filterDefs.map(f =>
      `<li class="dnd-item ${f.enabled ? "dnd-on" : "dnd-off"}" draggable="true" data-f="${f.name}">
        ${f.label}
      </li>`).join("");
    bindDnD();
    // Param change handlers → live apply
    els.filterCards.querySelectorAll(".fc-enable").forEach(cb =>
      cb.addEventListener("change", () => applyFilter(cb.dataset.f)));
    els.filterCards.querySelectorAll("[data-p]").forEach(inp =>
      inp.addEventListener("change", () => applyFilter(inp.dataset.f)));
  }

  async function applyFilter(name) {
    const card = els.filterCards.querySelector(`.filter-card[data-name="${name}"]`);
    const enabled = card.querySelector(".fc-enable").checked;
    const params = {};
    card.querySelectorAll("[data-p]").forEach(inp => {
      params[inp.dataset.p] = inp.type === "checkbox" ? inp.checked :
        (inp.tagName === "SELECT" ? inp.value : +inp.value);
    });
    try {
      await api("POST", "/api/filters/set", { name, enabled, params });
      setMsg($("hist-status") , "", "");
      await loadFilters();
    } catch (e) { toast(`Filter ${name}: ${e.message}`, "err"); }
  }

  function bindDnD() {
    let dragged = null;
    const items = els.filterOrderUl.querySelectorAll(".dnd-item");
    items.forEach(li => {
      li.addEventListener("dragstart", e => { dragged = li; li.classList.add("dragging"); });
      li.addEventListener("dragend", async () => {
        li.classList.remove("dragging");
        const order = [...els.filterOrderUl.querySelectorAll(".dnd-item")].map(x => x.dataset.f);
        try { await api("POST", "/api/filters/order", order); } catch (e) { toast(`Order: ${e.message}`, "err"); }
        loadFilters();
      });
      li.addEventListener("dragover", e => {
        e.preventDefault();
        const target = e.target.closest(".dnd-item");
        if (!target || target === dragged) return;
        const rect = target.getBoundingClientRect();
        const before = (e.clientY - rect.top) < rect.height / 2;
        els.filterOrderUl.insertBefore(dragged, before ? target : target.nextSibling);
      });
    });
  }
// ── trackers ─────────────────────────────────────────────
  async function loadTrackers() {
    try {
      const d = await api("GET", "/api/trackers");
      trackersCache = d.trackers;
      els.trackersList.innerHTML = trackersCache.map(t =>
        `<li class="pane-item" data-name="${t.name}">
           <span style="color:${t.active ? "#0f0" : "#f33"}">●</span> ${t.name}${t.enabled ? "" : " (off)"}
         </li>`).join("") || "<li class='pane-item'>none — click + Add</li>";
      els.trackersList.querySelectorAll(".pane-item").forEach(li =>
        li.addEventListener("click", () => openTracker(li.dataset.name)));
      const sd = await api("GET", "/api/scripts");
      $("trk-script").innerHTML = sd.scripts.map(s => `<option>${s.name}</option>`).join("");
      redrawCanvas();
    } catch (e) { console.warn(e); }
  }

  function openTrackerEditor(t) {
    els.trackerEmpty.style.display = "none";
    els.trackerEditor.style.display = "block";
    $("trk-name").value = t.name;
    $("trk-enabled").checked = t.enabled;
    const g = (t.gates && t.gates[0]) || {};
    $("trk-ax").value = (g.point_a || [0, 0])[0];
    $("trk-ay").value = (g.point_a || [0, 0])[1];
    $("trk-bx").value = (g.point_b || [0, 0])[0];
    $("trk-by").value = (g.point_b || [0, 0])[1];
    $("trk-thresh").value = g.threshold != null ? g.threshold : 128;
    $("trk-hyst").value = g.hysteresis != null ? g.hysteresis : 10;
    $("trk-inv").checked = !!g.inverted;
    const a = (t.actions && t.actions[0]) || { edge: "rising", command: "", enabled: true };
    $("trk-edge").value = a.edge || "rising";
    if (a.command) $("trk-script").value = a.command;
    $("trk-act-enabled").checked = a.enabled !== false;
  }

  $("btn-tracker-add").addEventListener("click", () => {
    // Qt flow: Add → click two points on the stream to draw the gate
    if (!trackersCache.some(t => t.name === `Tracker${trackersCache.length + 1}`))
      beginGateDraw(null);
    else
      openTrackerEditor({ name: `Tracker${trackersCache.length + 1}`, enabled: true,
        gates: [{ point_a: [100, 100], point_b: [400, 100], threshold: 128, hysteresis: 10 }],
        actions: [{ target: "script", command: "", edge: "rising", enabled: true }],
        color: [0, 255, 0] });
    selectedTracker = null;
  });

  function trackerFromForm() {
    return {
      name: $("trk-name").value.trim() || "Tracker",
      enabled: $("trk-enabled").checked,
      gates: [{ name: "Gate", point_a: [+$("trk-ax").value, +$("trk-ay").value],
                point_b: [+$("trk-bx").value, +$("trk-by").value],
                inverted: $("trk-inv").checked,
                threshold: +$("trk-thresh").value, hysteresis: +$("trk-hyst").value,
                edge_trigger: "both" }],
      actions: [{ target: "script", command: $("trk-script").value,
                  edge: $("trk-edge").value, enabled: $("trk-act-enabled").checked }],
      color: [0, 255, 0],
    };
  }
$("btn-tracker-save").addEventListener("click", async () => {
    const nt = trackerFromForm();
    const others = trackersCache.filter(t => t.name !== selectedTracker && t.name !== nt.name);
    try {
      await api("PUT", "/api/trackers", { trackers: [...others, nt] });
      selectedTracker = nt.name;
      await loadTrackers();
      els.trackersList.querySelectorAll(".pane-item").forEach(x =>
        x.classList.toggle("selected", x.dataset.name === nt.name));
    } catch (e) { toast(`Tracker save: ${e.message}`, "err"); }
  });

  // Gate settings apply live (Qt parity): Inverted / Threshold / Hysteresis
  for (const id of ["trk-inv", "trk-thresh", "trk-hyst"]) {
    $(id).addEventListener("change", async () => {
      if (!selectedTracker) return;
      const t = trackersCache.find(t => t.name === selectedTracker);
      if (!t || !t.gates || !t.gates.length) return;
      t.gates[0].inverted = $("trk-inv").checked;
      t.gates[0].threshold = +$("trk-thresh").value;
      t.gates[0].hysteresis = +$("trk-hyst").value;
      t.enabled = $("trk-enabled").checked;
      try { await api("PUT", "/api/trackers", { trackers: trackersCache }); }
      catch (e) { toast(`Gate update: ${e.message}`, "err"); }
    });
  }

  $("btn-tracker-delete").addEventListener("click", async () => {
    if (!selectedTracker || !confirm(`Delete ${selectedTracker}?`)) return;
    const others = trackersCache.filter(t => t.name !== selectedTracker);
    await api("PUT", "/api/trackers", { trackers: others });
    selectedTracker = null;
    els.trackerEditor.style.display = "none";
    els.trackerEmpty.style.display = "block";
    loadTrackers();
  });

  $("btn-tracker-reset").addEventListener("click", async () => {
    if (selectedTracker) await api("POST", `/api/trackers/${encodeURIComponent(selectedTracker)}/reset`);
  });

  function openTracker(name) {
    selectedTracker = name;
    els.trackersList.querySelectorAll(".pane-item").forEach(x =>
      x.classList.toggle("selected", x.dataset.name === name));
    const t = trackersCache.find(t => t.name === name);
    if (t) openTrackerEditor(t);
  }

  setInterval(async () => {
    const pane = document.querySelector('.mini-pane[data-pane="trackers"]');
    if (!pane || !pane.classList.contains("active") || !selectedTracker) return;
    try {
      // live trigger state → gate color + list dot
      const td = await api("GET", "/api/trackers");
      let changed = false;
      td.trackers.forEach(nt => {
        const cur = trackersCache.find(c => c.name === nt.name);
        if (cur && cur.active !== nt.active) { cur.active = nt.active; changed = true; }
      });
      if (changed) {
        els.trackersList.querySelectorAll(".pane-item").forEach(li => {
          const t = trackersCache.find(c => c.name === li.dataset.name);
          const dot = li.querySelector("span");
          if (t && dot) dot.style.color = t.active ? "#0f0" : "#f33";
        });
        redrawCanvas();
      }
      const d = await api("GET", `/api/trackers/${encodeURIComponent(selectedTracker)}/history`);
      const h = d.history || [];
      const edges = d.edges || [];
      const ctx = els.trkHistory.getContext("2d");
      const W = els.trkHistory.width, H = els.trkHistory.height;
      ctx.clearRect(0, 0, W, H);
      // y-axis ticks (0 / 128 / 255) + gridlines
      ctx.strokeStyle = "#333"; ctx.fillStyle = "#777"; ctx.font = "10px monospace";
      [0, 128, 255].forEach(v => {
        const y = H - (v / 255) * H;
        ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(W, y); ctx.stroke();
        ctx.fillText(v, 2, Math.max(9, y - 2));
      });
      if (!h.length) return;
      ctx.strokeStyle = "#4af"; ctx.lineWidth = 1.5; ctx.beginPath();
      h.forEach((v, i) => {
        const x = (i / Math.max(h.length - 1, 1)) * W;
        const y = H - (Math.min(255, Math.max(0, v)) / 255) * H;
        i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
      });
      ctx.stroke();
      ctx.lineWidth = 1;
      // edge-event dots (falling = green, rising = gray)
      edges.forEach((ev, i) => {
        if (!ev) return;
        const x = (i / Math.max(h.length - 1, 1)) * W;
        const y = H - (Math.min(255, Math.max(0, h[i])) / 255) * H;
        ctx.fillStyle = ev === "falling" ? "#0f0" : "#888";
        ctx.beginPath(); ctx.arc(x, y, 4, 0, Math.PI * 2); ctx.fill();
      });
      // draggable threshold line (live value of the form input)
      const th = +$("trk-thresh").value || 128;
      ctx.strokeStyle = "#c33"; ctx.setLineDash([4, 4]);
      ctx.beginPath(); ctx.moveTo(0, H - (th / 255) * H); ctx.lineTo(W, H - (th / 255) * H);
      ctx.stroke(); ctx.setLineDash([]);
      ctx.fillStyle = "#c33"; ctx.fillText(`thr ${th}`, W - 48, Math.max(9, H - (th / 255) * H - 3));
    } catch (e) {}
  }, 33);

  // drag the tracker threshold line vertically
  let thrDrag = false;
  els.trkHistory.addEventListener("pointerdown", e => {
    const r = els.trkHistory.getBoundingClientRect();
    const y = (e.clientY - r.top) * els.trkHistory.height / r.height;
    thrDrag = true;
    els.trkHistory.setPointerCapture(e.pointerId);
    setThrFromY(y);
  });
  function setThrFromY(y) {
    const H = els.trkHistory.height;
    const v = Math.max(0, Math.min(255, Math.round((1 - y / H) * 255)));
    $("trk-thresh").value = v;
  }
  els.trkHistory.addEventListener("pointermove", e => {
    if (!thrDrag) return;
    const r = els.trkHistory.getBoundingClientRect();
    setThrFromY((e.clientY - r.top) * els.trkHistory.height / r.height);
  });
  els.trkHistory.addEventListener("pointerup", async () => {
    if (!thrDrag) return;
    thrDrag = false;
    // persist the new threshold into the selected tracker's gate
    if (!selectedTracker) return;
    const t = trackersCache.find(t => t.name === selectedTracker);
    if (!t || !t.gates || !t.gates.length) return;
    t.gates[0].threshold = +$("trk-thresh").value;
    try { await api("PUT", "/api/trackers", { trackers: trackersCache }); }
    catch (e) { toast(`Threshold: ${e.message}`, "err"); }
  });

  // ── stream draw layer: tracker gates + histogram ROI ─────
  // Modes: null | "gate" (click 2 pts) | "roi" (drag rect)
  let drawMode = null, gatePts = [], roiDrag = null;
  let gateEditName = null, lastMouse = [0, 0], histRoi = null;
  // true full-resolution frame dims (state WS); the JPEG stream is downscaled,
  // so all gate/ROI coordinates must map to full-res frame pixels.
  const frameDims = { w: 0, h: 0 };
  const canvas = els.drawCanvas;

  function streamDims() {
    const img = $("stream");
    return { w: frameDims.w || img.naturalWidth || 1,
             h: frameDims.h || img.naturalHeight || 1 };
  }

  function syncCanvasSize() {
    const img = $("stream");
    if (!img.naturalWidth) return;
    canvas.width = img.clientWidth; canvas.height = img.clientHeight;
  }
  window.addEventListener("resize", syncCanvasSize);

  function canvasToFrame(x, y) {
    const d = streamDims();
    const img = $("stream");
    return [Math.round(x * d.w / img.clientWidth),
            Math.round(y * d.h / img.clientHeight)];
  }
  function canvasPos(e) {
    const r = canvas.getBoundingClientRect();
    return [(e.clientX - r.left) * canvas.width / r.width,
            (e.clientY - r.top) * canvas.height / r.height];
  }

  function redrawCanvas() {
    syncCanvasSize();
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    const d = streamDims();
    const dx = canvas.width / d.w, dy = canvas.height / d.h;
    // existing gates: red untriggered, green when triggered
    ctx.lineWidth = 2; ctx.font = "12px monospace";
    trackersCache.forEach(t => {
        if (!t.gates || !t.gates.length) return;
        const g = t.gates[0];
        const [pa, pb] = [g.point_a || [0, 0], g.point_b || [0, 0]];
        ctx.strokeStyle = t.active ? "#0f0" : "#f33";
        ctx.beginPath(); ctx.moveTo(pa[0] * dx, pa[1] * dy); ctx.lineTo(pb[0] * dx, pb[1] * dy); ctx.stroke();
        ctx.fillStyle = t.active ? "#0f0" : "#f33";
        ctx.fillText(t.name + (t.active ? " ●" : ""), pa[0] * dx + 4, pa[1] * dy - 4);
      });
    // histogram ROI (yellow dashed)
    if (histRoi) {
      ctx.strokeStyle = "#ff0"; ctx.setLineDash([6, 4]);
      ctx.strokeRect(histRoi[0] * dx, histRoi[1] * dy,
                     (histRoi[2] - histRoi[0]) * dx, (histRoi[3] - histRoi[1]) * dy);
      ctx.setLineDash([]);
    }
    // live drawing (orange)
    ctx.strokeStyle = "#f80";
    if (drawMode === "gate" && gatePts.length === 1) {
      ctx.beginPath(); ctx.moveTo(gatePts[0][0], gatePts[0][1]); ctx.lineTo(lastMouse[0], lastMouse[1]); ctx.stroke();
    }
    if (drawMode === "roi" && roiDrag) {
      const [x1, y1] = roiDrag.start, [x2, y2] = roiDrag.cur;
      ctx.strokeRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1));
    }
    // gate drag y tooltip
    if (gateDrag) {
      const g = gateDrag.t.gates[0];
      ctx.fillStyle = "#0f0"; ctx.font = "12px monospace";
      ctx.fillText(`y=${g.point_a[1]}`, lastMouse[0] + 10, lastMouse[1] - 8);
    }
  }
  canvas.addEventListener("mousedown", async e => {
    const [x, y] = canvasPos(e);
    if (!drawMode) {
      const g = hitGate(x, y);
      if (g) { gateDrag = g; return; }
      startPan(e);
      return;
    }
    if (drawMode === "gate") {
      gatePts.push([x, y]);
      if (gatePts.length === 2) {
        const [ax, ay] = canvasToFrame(...gatePts[0]);
        const [bx, by] = canvasToFrame(...gatePts[1]);
        if (gateEditName) await saveGatePoints(gateEditName, ax, ay, bx, by);
        else await createTrackerWithGate(`Tracker${trackersCache.length + 1}`, ax, ay, bx, by);
        exitDrawMode();
      }
    } else if (drawMode === "roi") {
      roiDrag = { start: [x, y], cur: [x, y] };
    }
  });
  canvas.addEventListener("mousemove", e => {
    lastMouse = canvasPos(e);
    if (drawMode === "roi" && roiDrag) roiDrag.cur = lastMouse;
    if (gateDrag) {
      const dy = (lastMouse[1] - gateDrag.y0) / (canvas.height / (streamDims().h || 1));
      gateDrag.t.gates[0].point_a[1] = Math.round(gateDrag.paY + dy);
      gateDrag.t.gates[0].point_b[1] = Math.round(gateDrag.pbY + dy);
      redrawCanvas();
      return;
    }
    if (panDrag) { doPan(e); return; }
    if (drawMode) redrawCanvas();
  });
  window.addEventListener("mouseup", async () => {
    if (gateDrag) {
      const t = gateDrag.t, g = t.gates[0];
      gateDrag = null;
      await saveGatePoints(t.name, g.point_a[0], g.point_a[1], g.point_b[0], g.point_b[1]);
      return;
    }
    panDrag = null;
    if (drawMode === "roi" && roiDrag) {
      const [x1, y1] = canvasToFrame(...roiDrag.start);
      const [x2, y2] = canvasToFrame(...roiDrag.cur);
      const roi = [Math.min(x1, x2), Math.min(y1, y2), Math.max(x1, x2), Math.max(y1, y2)];
      if (roi[2] - roi[0] > 4 && roi[3] - roi[1] > 4) {
        try { await api("POST", "/api/histogram/roi", { roi }); histRoi = roi; redrawCanvas(); }
        catch (e) { toast(`ROI: ${e.message}`, "err"); }
      }
      roiDrag = null;
      exitDrawMode();
    }
  });
  window.addEventListener("keydown", e => { if (e.key === "Escape") exitDrawMode(); });

  function exitDrawMode() {
    drawMode = null; gatePts = []; roiDrag = null; gateEditName = null;
    canvas.style.cursor = "default";
    redrawCanvas();
  }

  function beginGateDraw(editName) {
    drawMode = "gate"; gatePts = []; gateEditName = editName || null;
    canvas.style.cursor = "crosshair";
    toast(editName ? `Edit points for '${editName}': click two points on the stream`
                   : "Click two points on the stream to draw the gate");
  }

  async function saveGatePoints(name, ax, ay, bx, by) {
    const t = trackersCache.find(t => t.name === name);
    if (!t) return;
    t.gates = [{ ...t.gates[0], point_a: [ax, ay], point_b: [bx, by] }];
    try {
      await api("PUT", "/api/trackers", { trackers: trackersCache });
      toast(`Gate updated for ${name}`, "ok");
      loadTrackers();
    } catch (e) { toast(`Gate update: ${e.message}`, "err"); }
  }

  async function createTrackerWithGate(name, ax, ay, bx, by) {
    const t = { name, enabled: true,
      gates: [{ name: "Gate", point_a: [ax, ay], point_b: [bx, by],
                threshold: 128, hysteresis: 10, inverted: false, edge_trigger: "rising" }],
      actions: [], color: [0, 255, 0] };
    try {
      await api("PUT", "/api/trackers", { trackers: [...trackersCache, t] });
      toast(`${name} created`, "ok");
      selectedTracker = name;
      await loadTrackers();
      openTracker(name);
    } catch (e) { toast(`Tracker: ${e.message}`, "err"); }
  }

  $("btn-tracker-edit-points").addEventListener("click", () => {
    if (selectedTracker) beginGateDraw(selectedTracker);
  });

  // ── histogram pane ───────────────────────────────────────
  $("btn-hist-roi").addEventListener("click", () => {
    drawMode = "roi"; roiDrag = null;
    canvas.style.cursor = "crosshair";
    toast("Drag a rectangle on the stream to set the histogram ROI");
  });
  $("btn-hist-clear").addEventListener("click", async () => {
    try {
      await api("POST", "/api/histogram/roi", { roi: null });
      histRoi = null; redrawCanvas();
      setMsg($("hist-status"), "ROI cleared", "ok");
    } catch (e) { toast(`ROI: ${e.message}`, "err"); }
  });
  $("hist-mask-enable").addEventListener("change", () =>
    applyFilterDirect("histogram_mask", $("hist-mask-enable").checked,
      { hist_min: +$("hist-min").value, hist_max: +$("hist-max").value }));
  $("hist-log").addEventListener("change", e =>
    applyFilterDirect("log_transform", e.target.checked));
  $("fd-enable").addEventListener("change", e =>
    applyFilterDirect("frame_diff", e.target.checked,
      { delta: +$("fd-delta").value, threshold: +$("fd-thresh").value }));

  async function applyFilterDirect(name, enabled, params) {
    try { await api("POST", "/api/filters/set", { name, enabled, params: params || {} }); loadFilters(); }
    catch (e) { toast(`Filter ${name}: ${e.message}`, "err"); }
  }

  setInterval(async () => {
    const pane = document.querySelector('.mini-pane[data-pane="filters"]');
    if (!pane || !pane.classList.contains("active")) return;
    try {
      const d = await api("GET", "/api/histogram");
      if (d.roi) histRoi = d.roi;
      const bins = d.bins;
      const ctx = els.histCanvas.getContext("2d");
      const W = els.histCanvas.width, H = els.histCanvas.height;
      ctx.clearRect(0, 0, W, H);
      ctx.fillStyle = "#2af";
      const maxV = Math.max(...bins, 1);
      for (let i = 0; i < 256; i++) {
        const bh = (bins[i] / maxV) * (H - 2);
        ctx.fillRect((i / 256) * W, H - bh, W / 256, bh);
      }
      const mn = +$("hist-min").value, mx = +$("hist-max").value;
      ctx.strokeStyle = "#c33"; ctx.setLineDash([3, 3]); ctx.font = "10px monospace";
      [mn, mx].forEach(v => {
        ctx.beginPath(); ctx.moveTo((v / 255) * W, 0); ctx.lineTo((v / 255) * W, H); ctx.stroke();
        ctx.fillStyle = "#c33"; ctx.fillText(v, (v / 255) * W + 2, 10);
      });
      ctx.setLineDash([]);
      // y-axis ticks
      ctx.fillStyle = "#777";
      [0, 0.5, 1].forEach(f => {
        const y = H - f * (H - 2);
        ctx.fillText(Math.round(f * maxV), 2, Math.max(9, y - 2));
      });
    } catch (e) {}
  }, 33);

  // ── config (simple form + advanced raw JSON) ─────────────
  let configAdvanced = false;
  const CFG_FORM = [
    { key: "sim", label: "Simulation mode", type: "bool" },
    { key: "camera.exposure", label: "Camera Exposure", type: "num", min: 1, max: 100000 },
    { key: "camera.gain", label: "Camera Gain", type: "num", min: 0, max: 100 },
    { key: "camera.width", label: "Camera Width", type: "num", min: 64, max: 4096 },
    { key: "camera.height", label: "Camera Height", type: "num", min: 64, max: 4096 },
    { key: "camera.dynamic_range", label: "Dynamic Range", type: "num", min: 0, max: 100 },
    { key: "pumps.p1_setpoint", label: "Pump 1 setpoint", type: "num", min: 0, max: 1000 },
    { key: "pumps.p2_setpoint", label: "Pump 2 setpoint", type: "num", min: 0, max: 1000 },
    { key: "stage.x_step", label: "Stage X step", type: "num", min: 1, max: 10000 },
    { key: "stage.y_step", label: "Stage Y step", type: "num", min: 1, max: 10000 },
    { key: "stage.z_step", label: "Stage Z step", type: "num", min: 1, max: 10000 },
    { key: "clahe.enabled", label: "CLAHE enabled", type: "bool" },
    { key: "clahe.clip_limit", label: "CLAHE clip limit", type: "num", min: 0.5, max: 20, step: 0.5 },
    { key: "clahe.tile_grid", label: "CLAHE tile grid", type: "num", min: 2, max: 32 },
    { key: "stream_width", label: "Stream width", type: "num", min: 320, max: 1920 },
    { key: "stream_height", label: "Stream height", type: "num", min: 240, max: 1200 },
  ];
  const getPath = (obj, path) => path.split(".").reduce((o, k) => (o == null ? o : o[k]), obj);
  const setPath = (obj, path, v) => {
    const ks = path.split(".");
    let o = obj;
    for (let i = 0; i < ks.length - 1; i++) { o[ks[i]] = o[ks[i]] || {}; o = o[ks[i]]; }
    o[ks[ks.length - 1]] = v;
  };
  let cfgCache = {};

  function renderConfigForm() {
    $("config-form").innerHTML = CFG_FORM.map(f => {
      const v = getPath(cfgCache, f.key);
      if (f.type === "bool")
        return `<label class="cfg-row"><span>${f.label}${f.hint ? ` <em class="subtle">(${f.hint})</em>` : ""}</span>
          <input type="checkbox" data-cfg="${f.key}" ${v ? "checked" : ""}></label>`;
      return `<label class="cfg-row"><span>${f.label}</span>
        <input type="number" data-cfg="${f.key}" min="${f.min}" max="${f.max}" step="${f.step || 1}" value="${v ?? 0}"></label>`;
    }).join("");
    $("config-form").querySelectorAll("[data-cfg]").forEach(inp =>
      inp.addEventListener("change", () => {
        setPath(cfgCache, inp.dataset.cfg,
                inp.type === "checkbox" ? inp.checked : +inp.value);
        els.configEditor.value = JSON.stringify(cfgCache, null, 2);
      }));
  }

  async function loadConfig() {
    try {
      cfgCache = await api("GET", "/api/config");
      els.configEditor.value = JSON.stringify(cfgCache, null, 2);
      renderConfigForm();
      setMsg(els.configStatus, "");
      // populate video-load dropdown (recordings/ test playback)
      try {
        const vids = await api("GET", "/api/recordings");
        const sel = $("cfg-video-select");
        sel.innerHTML = `<option value="">— Load a recording —</option>` +
          vids.map(v => `<option value="${v}">${v}</option>`).join("");
      } catch { /* non-fatal */ }
    } catch (e) { setMsg(els.configStatus, e.message, "err"); }
  }

  $("btn-load-video").addEventListener("click", async () => {
    const p = $("cfg-video-select").value;
    if (!p) return setMsg(els.configStatus, "Select a video first", "err");
    try {
      await api("POST", `/api/camera/start?filepath=${encodeURIComponent(p)}`);
      setMsg(els.configStatus, `Loaded ${p}`, "ok");  // sim badge updates on next /api/state poll
      setMsg(els.configStatus, `Loaded ${p}`, "ok");
    } catch (e) { setMsg(els.configStatus, e.message, "err"); }
  });

  $("btn-config-mode").addEventListener("click", () => {
    configAdvanced = !configAdvanced;
    $("config-form").style.display = configAdvanced ? "none" : "";
    els.configEditor.style.display = configAdvanced ? "" : "none";
    $("btn-config-mode").textContent = configAdvanced ? "Simple (form)" : "Advanced (raw JSON)";
    if (configAdvanced) els.configEditor.value = JSON.stringify(cfgCache, null, 2);
    else loadConfig();
  });

  async function saveConfig() {
    let cfg;
    if (configAdvanced) {
      try { cfg = JSON.parse(els.configEditor.value); }
      catch (e) { return setMsg(els.configStatus, `Invalid JSON: ${e.message}`, "err"); }
    } else {
      cfg = cfgCache;
    }
    try {
      await api("POST", "/api/config", cfg);
      setMsg(els.configStatus, "Saved", "ok");
    } catch (e) { setMsg(els.configStatus, e.message, "err"); }
  }
  $("btn-config-save").addEventListener("click", saveConfig);

  async function applyCurrentConfig() {
    let cfg;
    if (configAdvanced) {
      try { cfg = JSON.parse(els.configEditor.value); }
      catch (e) { return setMsg(els.configStatus, `Invalid JSON: ${e.message}`, "err"); }
    } else {
      cfg = cfgCache;
    }
    try {
      const r = await api("POST", "/api/system/apply-config", cfg);
      setMsg(els.configStatus, `Applied — source: ${r.source}, pumps: ${r.pumps}, stage: ${r.stage}`, "ok");
      refreshPumpRanges();
    } catch (e) { setMsg(els.configStatus, e.message, "err"); }
  }
  $("btn-config-apply").addEventListener("click", applyCurrentConfig);

  $("btn-restart-all").addEventListener("click", async () => {
    try {
      const r = await api("POST", "/api/system/apply-config", {});
      toast(`Devices restarted — camera: ${r.source}, pumps: ${r.pumps}, stage: ${r.stage}`, "ok");
      refreshPumpRanges();
    } catch (e) { toast(`Restart: ${e.message}`, "err"); }
  });

  $("btn-config-reload").addEventListener("click", loadConfig);

  // Defer MJPEG src to after load: an endless multipart stream never fires
  // the window load event, which breaks automated browsers waiting on load.
  window.addEventListener("load", () => {
    $("stream").src = "/stream.mjpeg";
    loadFilters();
  });
  $("stream").addEventListener("load", () => { syncCanvasSize(); redrawCanvas(); });

  // ── v3: zoom/pan, gate-bar drag, keyboard jog, hist line drag, buttons ──
  let gateDrag = null, panDrag = null, zoom = 1, panX = 0, panY = 0;

  function distToSeg(px, py, x1, y1, x2, y2) {
    const dx = x2 - x1, dy = y2 - y1;
    const l2 = dx * dx + dy * dy || 1;
    const t = Math.max(0, Math.min(1, ((px - x1) * dx + (py - y1) * dy) / l2));
    return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
  }

  function hitGate(x, y) {
    const d = streamDims();
    const dx = canvas.width / d.w, dy = canvas.height / d.h;
    for (const t of trackersCache) {
      if (!t.gates || !t.gates.length) continue;
      const g = t.gates[0];
      if (distToSeg(x, y, g.point_a[0] * dx, g.point_a[1] * dy,
                    g.point_b[0] * dx, g.point_b[1] * dy) < 8)
        return { t, y0: y, paY: g.point_a[1], pbY: g.point_b[1] };
    }
    return null;
  }

  function applyZoomTransform() {
    $("zoomer").style.transform = `scale(${zoom}) translate(${panX}px, ${panY}px)`;
  }
  function startPan(e) {
    if (zoom <= 1) return;
    panDrag = { x: e.clientX, y: e.clientY, px: panX, py: panY };
  }
  function doPan(e) {
    panX = panDrag.px + (e.clientX - panDrag.x) / zoom;
    panY = panDrag.py + (e.clientY - panDrag.y) / zoom;
    applyZoomTransform();
  }
  $("stream-container").addEventListener("wheel", e => {
    e.preventDefault();
    const delta = e.deltaY < 0 ? 1.2 : 1 / 1.2;
    const nz = Math.max(1, Math.min(8, zoom * delta));
    if (nz === zoom) return;
    // zoom to cursor: keep the content point under the mouse fixed
    const rect = $("stream-container").getBoundingClientRect();
    const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
    // screen = z * (content + pan)  →  pan' = s/z' - s/z + pan
    panX = sx / nz - sx / zoom + panX;
    panY = sy / nz - sy / zoom + panY;
    zoom = nz;
    if (zoom === 1) { panX = panY = 0; }
    applyZoomTransform();
  }, { passive: false });
  $("stream-container").addEventListener("dblclick", () => { zoom = 1; panX = panY = 0; applyZoomTransform(); });

  // keyboard stage jog (document-level; only when stream container focused).
  // Game-style continuous jog: own repeat timer while key held (no OS key-repeat delay).
  const KEYMAP = { w: ["y", 1], s: ["y", -1], a: ["x", -1], d: ["x", 1],
                   " ": ["z", 1], shift: ["z", -1] };
  const heldKeys = new Set();
  let jogTimer = null;
  function jogTick() {
    for (const k of heldKeys) {
      const m = KEYMAP[k];
      if (m) wsSend({ command: "stage_jog", axis: m[0], delta: m[1] });
    }
  }
  function jogKey(e) {
    return e.key === "Shift" ? "shift" : e.key.toLowerCase();
  }
  document.addEventListener("keydown", e => {
    if (document.activeElement !== $("stream-container")) return;
    if (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA") return;
    const k = jogKey(e);
    if (!KEYMAP[k]) return;
    e.preventDefault();
    if (!heldKeys.has(k)) {
      heldKeys.add(k);
      jogTick();                       // immediate first step
      if (!jogTimer) jogTimer = setInterval(jogTick, 120);
    }
  });
  document.addEventListener("keyup", e => {
    heldKeys.delete(jogKey(e));
    if (!heldKeys.size && jogTimer) { clearInterval(jogTimer); jogTimer = null; }
  });
  window.addEventListener("blur", () => {
    heldKeys.clear();
    if (jogTimer) { clearInterval(jogTimer); jogTimer = null; }
  });

  // draggable histogram min/max lines
  let histDrag = null;
  els.histCanvas.addEventListener("pointerdown", e => {
    const r = els.histCanvas.getBoundingClientRect();
    const x = (e.clientX - r.left) * els.histCanvas.width / r.width;
    const mn = (+$("hist-min").value / 255) * els.histCanvas.width;
    const mx = (+$("hist-max").value / 255) * els.histCanvas.width;
    if (Math.abs(x - mn) < 7) histDrag = "min";
    else if (Math.abs(x - mx) < 7) histDrag = "max";
    if (histDrag) els.histCanvas.setPointerCapture(e.pointerId);
  });
  els.histCanvas.addEventListener("pointermove", e => {
    if (!histDrag) return;
    const r = els.histCanvas.getBoundingClientRect();
    const x = (e.clientX - r.left) * els.histCanvas.width / r.width;
    const v = Math.max(0, Math.min(255, Math.round(x / els.histCanvas.width * 255)));
    if (histDrag === "min") $("hist-min").value = Math.min(v, +$("hist-max").value - 1);
    else $("hist-max").value = Math.max(v, +$("hist-min").value + 1);
    applyFilterDirect("histogram_mask", $("hist-mask-enable").checked,
      { hist_min: +$("hist-min").value, hist_max: +$("hist-max").value });
  });
  els.histCanvas.addEventListener("pointerup", () => { histDrag = null; });

  // buttons: bit depth, restart camera, refresh devices
  $("btn-bd-apply").addEventListener("click", async () => {
    try {
      await api("POST", "/api/camera/settings", { bit_depth: +$("cam-bitdepth").value });
      toast(`Bit depth ${$("cam-bitdepth").value} applied`, "ok");
    } catch (e) { toast(`Bit depth: ${e.message}`, "err"); }
  });
  $("btn-restart-camera").addEventListener("click", async () => {
    try {
      const r = await api("POST", "/api/system/restart-camera");
      toast(`Camera source: ${r.source}`, "ok");
    } catch (e) { toast(`Restart: ${e.message}`, "err"); }
  });
  $("btn-refresh-devices").addEventListener("click", async () => {
    try {
      const r = await api("POST", "/api/devices/refresh");
      toast(r.cameras.length ? `Found: ${r.cameras.join(", ")}` : "No cameras found — sim active", r.cameras.length ? "ok" : "err");
    } catch (e) { toast(`Refresh: ${e.message}`, "err"); }
  });

  // collapsible sections: wrap each mini-pane fieldset in <details>
  document.querySelectorAll(".mini-pane fieldset.groupbox").forEach(fs => {
    const d = document.createElement("details");
    d.className = "collapsible";
    d.open = true;
    const legend = fs.querySelector("legend");
    const s = document.createElement("summary");
    const span = document.createElement("span");
    span.className = "collapsible-title";
    span.textContent = legend ? legend.textContent : "Section";
    if (legend) legend.remove();
    s.appendChild(span);
    // summary must be the FIRST CHILD of <details> for the browser to render it
    fs.parentNode.insertBefore(d, fs);
    d.appendChild(s);
    d.appendChild(fs);
  });

  refreshPumpRanges();
  loadCameraInfo();
  loadStageSettings();
  connect();
})();