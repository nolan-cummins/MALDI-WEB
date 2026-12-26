"use strict";
(function() {
  window.addEventListener("error", e => {
    console.error("BOOT-ERROR:", e.message, "line", e.lineno);
    const banner = $("error-banner");
    if (banner) { banner.textContent = `UI error: ${e.message}`; banner.style.display = "block"; }
  });
  const $ = (id) => document.getElementById(id);
  const els = {
    recBadge: $("rec-indicator"),
    fpsVal: $("fps-val"), droppedVal: $("dropped-val"),
    deviceStatus: $("device-status"), errorBanner: $("error-banner"),
    recordStatus: $("record-status"),
    btnRecord: $("btn-record"), btnStopRecord: $("btn-stop-record"),
    pumpControls: $("pump-controls"), stageControls: $("stage-controls"),
    ovRec: $("ov-rec"), ovElapsed: $("ov-elapsed"),
    camDevice: $("cam-device"), camStatus: $("cam-status"),
    recLocation: $("rec-location"), recFps: $("rec-fps"),
    scriptsList: $("scripts-list"), scriptName: $("script-name"),
    scriptEditor: $("script-editor"), scriptMsg: $("script-msg"),
    scriptStatus: $("script-status"),
    filterOrderUl: $("filter-order"), filterCards: $("filter-cards"),
    drawCanvas: $("draw-canvas"),
    // P24: the histogram canvas is created in JS (see createHistogramCanvas) and
    // mounted into the Histogram Mask card, so it does not exist in the markup at
    // load time. Built eagerly here so `els.histCanvas` is never null when the
    // drag listeners below bind to it.
    histCanvas: null,
    trackersList: $("trackers-list"), trackerEmpty: $("tracker-editor-empty"),
    trackerEditor: $("tracker-editor"), trkHistory: $("trk-history"),
  };

  /* A canvas is a bitmap. The markup shipped fixed attributes (hist-canvas
     width="380") and CSS then stretched the element to fill the pane, so a
     380px-wide image was being blown up to whatever the pane happened to be:
     visibly soft on a wide window, and the y-axis labels turned to mush. The
     backing store has to track the DISPLAYED size times the device pixel
     ratio, or there are not enough pixels to fill it.

     The context is pre-scaled by dpr, so every drawing routine keeps working
     in CSS pixels and no coordinate maths below has to learn about dpr. */
  function fitCanvas(el, cssHeight) {
    const dpr = window.devicePixelRatio || 1;
    const rect = el.getBoundingClientRect();
    const W = Math.max(1, Math.round(rect.width || el.width));
    const H = Math.max(1, Math.round(cssHeight != null ? cssHeight
                 : (rect.height || el.height)));
    const pw = Math.round(W * dpr), ph = Math.round(H * dpr);
    if (el.width !== pw || el.height !== ph) { el.width = pw; el.height = ph; }
    el._cssW = W; el._cssH = H; el._dpr = dpr;
    // Assigning .width/.height resets the context state, so the scale has to be
    // re-applied on every call, not only when the size changed.
    const ctx = el.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { W, H, ctx };
  }
  // The displayed (CSS pixel) size of a fitted canvas. Pointer maths and the
  // plot<->value mapping must use these, not el.width/el.height, which are now
  // dpr-scaled device pixels.
  const cssSize = (el) => ({ W: el._cssW || el.width, H: el._cssH || el.height });

  let ws = null, trackerWS = null, reconnectTimer = null, trackerSeq = 0, trackerTelemetry = null, lastError = "";
  let trackerRenderQueued = false;
  const trackerPulses = new Map();
  const TRACKER_FLASH_MS = 50;
  const TRACKER_FLASH_COOLDOWN_MS = 100;
  let sourceFps = 0;
  let lastSource = null;
  let stageStep = 100;
  // Stage pane units. Positions are steps on the wire, always. In µm mode they
  // are shown and typed in microns, and whatever is typed snaps to the nearest
  // whole step, so the field only ever holds a position the stage can reach.
  const STAGE_MAX = 50000;        // what the Max buttons set speed and accel to
  let stageUnit = "steps", stageUps = 0.62, stageLast = null;
  try { if (localStorage.getItem("maldi.stageUnit") === "um") stageUnit = "um"; } catch (e) { /* default */ }
  const stageShow = steps => (stageUnit === "um" ? Number(steps) * stageUps : Number(steps)).toFixed(2);
  const stageRead = text => (stageUnit === "um" ? Math.round(Number(text) / stageUps) : Number(text));
  const stageUnitName = () => (stageUnit === "um" ? "µm" : "steps");
  let pumpRanges = [];
  let filterOrder = [], filterAvail = [];
  // P13: last split cv2.THRESH_OTSU chose, from GET /api/filters.
  let otsuValue = null;
  let trackersCache = [], selectedTracker = null, openingTracker = false;
  let wallDebug = null, wallTimer = null;      // see "Wall detection debug"
  // P20: the ROI the scope switches are measured against, and each filter card's
  // own collapse state. Both are view state, not server state.
  let currentRoi = null;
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

  async function origApi(method, url, body) {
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
  // A settings dialog owns one fragment of config.json (one filter, one stage
  // axis), so a save MERGES rather than replaces , otherwise saving one
  // filter's defaults would silently delete every other filter's.
  // The cache is refreshed on demand rather than only at boot: a save that
  // happens before the boot fetch resolves would otherwise merge into {} and
  // wipe the rest of the file.
  let configCache = null;
  let configLoaded = null;
  async function loadSavedConfig() {
    if (!configLoaded) {
      configLoaded = origApi("GET", "/api/config")
        .then((c) => { configCache = c; return c; })
        .catch(() => { configCache = {}; return configCache; });
    }
    return configLoaded;
  }
  async function api(method, url, body) {
    if (method === "POST" && url === "/api/config") {
      await loadSavedConfig();
      const merged = deepMerge(structuredClone(configCache || {}), body || {});
      const result = await origApi(method, url, merged);
      configCache = merged;
      return result;
    }
    return origApi(method, url, body);
  }
  function setMsg(el, text, cls) { el.textContent = text; el.className = "msg " + (cls || ""); }
  function wsSend(obj) { if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(obj)); }

  // ── async confirm ─────────────────────────────────────────────
  // Native confirm() is synchronous: it blocks the main thread until the user
  // answers, which freezes the MJPEG stream, the rAF plot and the WebSocket
  // handlers for the whole time the dialog is up. This is the non-blocking
  // replacement, and it also dismisses on backdrop click or Escape.
  function askConfirm({ title = "Are you sure?", body = "", okLabel = "Confirm",
                        okClass = "btn btn-stop" } = {}) {
    const dlg = $("confirm-dialog");
    $("confirm-title").textContent = title;
    // textContent, not innerHTML: the subject is often a user-supplied name.
    $("confirm-body").textContent = body;
    const ok = $("confirm-ok");
    ok.textContent = okLabel;
    ok.className = okClass;
    if (dlg.open) dlg.close();
    return new Promise(resolve => {
      let settled = false;
      const finish = (value) => {
        if (settled) return;
        settled = true;
        dlg.removeEventListener("close", onClose);
        dlg.removeEventListener("cancel", onCancel);
        dlg.removeEventListener("click", onBackdrop);
        resolve(value);
      };
      const onClose = () => finish(dlg.returnValue === "confirm");
      const onCancel = () => { dlg.returnValue = "cancel"; };
      // Clicking the backdrop lands on the <dialog> element itself, because
      // ::backdrop is not an event target.
      const onBackdrop = (e) => { if (e.target === dlg) { dlg.returnValue = "cancel"; dlg.close(); } };
      dlg.addEventListener("close", onClose);
      dlg.addEventListener("cancel", onCancel);
      dlg.addEventListener("click", onBackdrop);
      dlg.showModal();
      // Focus the safe option so Enter does not destroy anything by reflex.
      $("confirm-cancel").focus();
    });
  }

  document.querySelectorAll(".tab").forEach(btn => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab, .tab-page").forEach(x => x.classList.remove("active"));
      btn.classList.add("active");
      $(`tab-${btn.dataset.tab}`).classList.add("active");
      if (btn.dataset.tab === "scripts") loadScripts();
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
    // A reconnect means the server may have restarted, which ends the MJPEG
    // response too; the <img> would keep its last frame forever.
    ws.onopen = () => { if (connect.opened) reattachStream(); connect.opened = true; };
    ws.onclose = () => { clearTimeout(reconnectTimer); reconnectTimer = setTimeout(connect, 2000); };
    ws.onmessage = (ev) => {
      if (ev.data instanceof Blob) return;
      let st;
      try { st = JSON.parse(ev.data); }
      catch (e) {
        // Said once, not swallowed: an unparseable state message used to be
        // dropped silently, which left the frame size unknown and every ROI
        // and gate mapped at the preview JPEG's scale.
        if (!connect.warned) { connect.warned = true; console.warn("state message is not valid JSON", e); }
        return;
      }
      try { updateUI(st); } catch (e) {}
    };
  }

  // Server sends only the samples produced since our last frame (plus a full
  // seed on connect / after a reset). Reassemble the plot window locally so the
  // wire cost per tick is proportional to new samples, not to the whole history.
  const TELEMETRY_MAX = 500;
  const trackerHistory = new Map();

  function applyTelemetryDelta(frame) {
    let entry = trackerHistory.get(frame.name);
    if (!entry || frame.seed) {
      entry = { history: [], edges: [], total: frame.total };
      trackerHistory.set(frame.name, entry);
    }
    entry.history.push(...frame.h);
    entry.edges.push(...frame.e);
    if (entry.history.length > TELEMETRY_MAX) {
      const drop = entry.history.length - TELEMETRY_MAX;
      entry.history.splice(0, drop); entry.edges.splice(0, drop);
    }
    entry.total = frame.total;
    frame.history = entry.history;
    frame.edges = entry.edges;
  }

  function connectTrackers() {
    if (trackerWS && (trackerWS.readyState === WebSocket.OPEN || trackerWS.readyState === WebSocket.CONNECTING)) return;
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    trackerWS = new WebSocket(`${proto}//${location.host}/ws/trackers`);
    trackerWS.onmessage = ev => {
      if (ev.data instanceof Blob) return;
      try {
        const payload = JSON.parse(ev.data);
        if (payload.seq < trackerSeq) return;
        trackerSeq = payload.seq;
        trackerTelemetry = payload.trackers || [];
        if (payload.stage) gridStage(payload.stage);
        for (const frame of trackerTelemetry) applyTelemetryDelta(frame);
        if (!trackerRenderQueued) {
          trackerRenderQueued = true;
          requestAnimationFrame(() => {
            trackerRenderQueued = false;
            for (const nt of trackerTelemetry) {
              const current = trackersCache.find(t => t.name === nt.name);
              if (current) {
                current.active = nt.active;
                if (nt.last_edge && nt.last_edge !== current.last_edge) {
                  const previous = trackerPulses.get(nt.name);
                  if (!previous || previous.edge !== nt.last_edge || performance.now() - previous.started >= TRACKER_FLASH_COOLDOWN_MS)
                    // P24: carry which gate fired, so an array tracker's start
                    // and end lines light independently. Omitting it made the
                    // array's gate lookup fall through to "no gate recorded" and
                    // the name never went green.
                    trackerPulses.set(nt.name, { edge: nt.last_edge,
                                                 gate: nt.last_edge_gate || null,
                                                 started: performance.now() });
                }
                current.last_edge = nt.last_edge; current.last_edge_at = nt.last_edge_at;
                // Measurements and overlay geometry arrive per frame here rather
                // than on the REST config load, so the readout and the channel /
                // droplet contours stay live without re-fetching the tracker.
                current.count = nt.count; current.width_px = nt.width_px; current.speed_px_s = nt.speed_px_s;
                if (nt.partial_discards != null) current.partial_discards = nt.partial_discards;
                // Array readout inputs: the objective's um/px, the channel width
                // and the run's mean speed, from which the flow rate is derived.
                current.um_per_px = nt.um_per_px ?? null;
                current.flow_rate_nl_min = nt.flow_rate_nl_min ?? null;
                current.volume_nl = nt.volume_nl ?? null;
                current.depth_um = nt.depth_um ?? null;
                if (nt.quad) current.quad = nt.quad;
                if (nt.contours) current.contours = nt.contours;
                // The two threshold crossings that bounded the last counted
                // droplet, drawn on the plot so the operator can see the exact
                // pair the counter acted on. Named droplet_* because `edges` is
                // already the line-gate telemetry history on this object.
                if (nt.droplet_edges) current.droplet_edges = nt.droplet_edges;
              }
            }
            if (document.querySelector('.mini-pane[data-pane="trackers"]')?.classList.contains("active")) renderTrackerPlot();
            renderTrackerColors();
            redrawCanvas();
          });
        }
      } catch (e) {}
    };
    trackerWS.onclose = () => { trackerWS = null; setTimeout(connectTrackers, 1500); };
  }

  function updateUI(st) {
    // A new source (camera <-> video, or another file) gets a fresh stream
    // connection, so nothing a dead or finished one left on screen survives it.
    const srcKey = st.source ? `${st.source.type}|${st.source.path}` : "";
    if (updateUI.srcKey !== undefined && srcKey !== updateUI.srcKey) reattachStream();
    updateUI.srcKey = srcKey;
    frameDims.w = st.frame_w || 0;
    frameDims.h = st.frame_h || 0;
    if (frameDims.w && frameDims.h) {
      $("stream-container").style.setProperty("--stream-aspect", `${frameDims.w} / ${frameDims.h}`);
      // The same ratio as a plain NUMBER, so CSS can multiply it by the
      // available height to size the column. The left grid track is fit-content,
      // which means it tracks the widest child , and the FPS bar is a
      // normal-flow sibling whose text width changes as the digits change
      // ("85.8" -> "100.0"), which visibly resized the camera. Sizing the track
      // from the aspect ratio and the height budget makes the width independent
      // of every text in the column.
      // On the ROOT, not on the container: custom properties inherit downward,
      // so a var set on #stream-container is invisible to its own parent grid.
      document.documentElement.style.setProperty("--stream-ar", frameDims.w / frameDims.h);
    }
    // The rate the source is ACTUALLY delivering, against the ceiling the
    // camera can deliver at the current exposure, width and height. When the
    // backend cannot keep up the two diverge, and that gap is the whole point,
    // so it is shown as one "a / b" figure rather than a number that has to be
    // compared against something on another part of the screen.
    //
    // The left number is the real capture rate (frames the loop actually pulled
    // per second), NOT 1000/total_ms. The timings panel used to derive a "rate"
    // that way, which is meaningless: total_ms includes the blocking wait for
    // the next frame, so its reciprocal is not a rate at all. It reported 191
    // fps on a camera doing 165.6.
    const measured = st.fps_measured || 0;
    const maxFps = st.fps_nominal || st.fps || 0;
    const shown = measured > 0 ? measured : maxFps;
    const lagging = measured > 0 && maxFps > 0 && measured < maxFps * 0.95;
    sourceFps = shown;
    els.fpsVal.textContent = shown > 0
      ? `${shown.toFixed(1)} / ${maxFps.toFixed(1)} fps` : "n/a";
    els.fpsVal.title = measured > 0
      ? `${measured.toFixed(1)} fps measured, against a ${maxFps.toFixed(1)} fps ceiling`
      : "measured fps unavailable";
    els.fpsVal.style.color = lagging ? "#ffd27a" : "";
    els.droppedVal.textContent = st.frames_dropped;
    els.recBadge.style.display = st.recording ? "inline" : "none";
    els.ovRec.style.display = st.recording ? "inline-block" : "none";
    // P21: Stop stays available while recording, and Record is blocked again as
    // soon as a stop begins , the previous session is still being written.
    els.btnRecord.disabled = st.recording || st.record_draining;
    els.btnStopRecord.disabled = !st.recording;
    if (st.recording) {
      els.btnRecord.classList.add("btn-rec-active");
      if (recStartedAt === null) recStartedAt = Date.now();
      const s = (Date.now() - recStartedAt) / 1000;
      els.ovElapsed.style.display = "inline";
      els.ovElapsed.textContent = `Elapsed: ${s.toFixed(2)}s`;
      // PHASE 1: the backlog is the honest number -- it is what the encoder has
      // yet to write -- but it is also now the EARLY WARNING that matters. A
      // non-zero `rec_raw_full` means frames are being REFUSED outright, which
      // is real loss, so it is shown while it happens rather than only being
      // discovered in the manifest after the fact.
      const refused = (st.rec_raw_full || 0) + (st.rec_filt_full || 0);
      els.recordStatus.textContent = refused
        ? `Recording — ${refused} frames REFUSED at the recorder feed`
        : st.record_backlog
          ? `Encoding , ${st.record_backlog} frames queued`
          : "Encoding , caught up";
    } else {
      els.btnRecord.classList.remove("btn-rec-active");
      recStartedAt = null;
      els.ovElapsed.style.display = "none";
      // Leave the drain message up while it lasts; clear it only once finished,
      // otherwise it flickers empty for a frame between Stop and the first poll.
      if (!st.record_draining) els.recordStatus.textContent = "";
    }
    syncRecordState(st);
    renderChips(st.devices, st.watchdog || {});
    renderTransport(st.source);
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
  const OK_STATUS = new Set(["streaming", "connected", "video", "live"]);
  const WARN_STATUS = new Set(["connecting", "stopped", "starting"]);
  function renderChips(devices, wd) {
    let html = "";
    for (const [name, status] of Object.entries(devices)) {
      const wdState = (wd[name] || {}).state || "";
      // "unavailable"/"disconnected" is an expected state without hardware, not a fault.
      let cls = OK_STATUS.has(status) ? "chip-ok"
              : WARN_STATUS.has(status) ? "chip-warn"
              : (status === "unavailable" || status === "disconnected") ? "chip-idle"
              : "chip-err";
      if (wdState && wdState !== "healthy") cls = WARN_STATES.includes(wdState) ? "chip-warn" : "chip-err";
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

  // The slider's top end, remembered per pump; never above the pump's own range.
  function pumpSliderMax(i, hi) {
    try {
      const v = Number(localStorage.getItem(`maldi.pumpMax.${i}`));
      if (Number.isFinite(v) && v >= 1) return Math.min(hi, v);
    } catch (e) {}
    return hi;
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
          <label class="pump-max subtle" title="Top of the slider, for finer control at low pressure. The pump's own limit (up to 7 bar) is unchanged.">Slider max
            <input type="number" min="1" max="${range[1]}" step="any" value="${pumpSliderMax(i, range[1])}" data-idx="${i}" class="pump-max-num"> mBar</label>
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
      els.pumpControls.querySelectorAll(".pump-max-num").forEach(inp => {
        const apply = () => {
          const i = +inp.dataset.idx, hi = (pumpRanges[i] || [0, 1000])[1];
          let v = Number(inp.value);
          if (!Number.isFinite(v) || v <= 0) v = hi;
          v = Math.min(hi, Math.max(1, v));
          inp.value = v;
          try { localStorage.setItem(`maldi.pumpMax.${i}`, String(v)); } catch (e) {}
          const sl = els.pumpControls.querySelector(`.pump-slider[data-idx="${i}"]`);
          if (sl) { sl.max = v; sl.value = els.pumpControls.querySelector(`.pump-num[data-idx="${i}"]`).value; }
        };
        inp.addEventListener("change", apply);
      });
      els.pumpControls.querySelectorAll(".pump-slider").forEach(sl => {
        const i = +sl.dataset.idx;
        sl.max = pumpSliderMax(i, (pumpRanges[i] || [0, 1000])[1]);
      });
      els.pumpControls.querySelectorAll(".pump-zero").forEach(b =>
        b.addEventListener("click", () => wsSend({ command: "zero_pump", idx: +b.dataset.idx })));
      pumpsBuilt = true;
    }
    for (let i = 0; i < pressures.length; i++) {
      const sp = (setpoints && setpoints[i] != null) ? setpoints[i] : 0;
      const cur = els.pumpControls.querySelector(`.pump-current[data-idx="${i}"]`);
      if (cur) cur.textContent = pressures[i] == null ? "n/a" : `${Number(pressures[i]).toFixed(2)} mBar`;
      const num = els.pumpControls.querySelector(`.pump-num[data-idx="${i}"]`);
      const sl = els.pumpControls.querySelector(`.pump-slider[data-idx="${i}"]`);
      // don't stomp a control the user is editing or has changed without feedback yet
      if (num && document.activeElement !== num && +num.value !== sp) num.value = sp.toFixed(0);
      if (sl && document.activeElement !== sl && +sl.value !== sp) sl.value = sp;
    }
  }

  // Camera Controls: slider <-> number sync, applied LIVE as you drag.
//
// Exposure, gain, width and height all apply to the running camera, so they no
// longer need an Apply button: waiting for a click meant the displayed value and
// the sensor disagreed until the operator noticed and pressed it. Requests are
// debounced because a drag emits an `input` event per pixel of travel and each
// one is a round trip that reconfigures the camera. Bit depth is the exception
// and keeps its own Apply (see index.html): the pixel format is negotiated at
// Open(), so it needs a restart rather than a live write.
const CAM_LIVE_APPLY_MS = 45;
const camTimers = {};
// One shared reconciliation timer for every setting. See applyLive().
let camInfoTimer = null;
function scheduleCameraInfoRefresh() {
  clearTimeout(camInfoTimer);
  camInfoTimer = setTimeout(() => { camInfoTimer = null; loadCameraInfo(); }, 60);
}
  document.querySelectorAll(".cam-row").forEach(row => {
    const slider = row.querySelector(".cam-slider"), num = row.querySelector(".cam-num");
    if (!slider || !num) return;  // non-slider rows (bit depth, restart)
    const setting = row.dataset.setting;
    if (!setting) return;

    async function applyLive(value, {quiet = false} = {}) {
      try {
        await api("POST", "/api/camera/settings", { [setting]: +value });
        if (!quiet) {
          setMsg(els.camStatus, `${setting} = ${value} applied`, "ok");
          setTimeout(() => setMsg(els.camStatus, ""), 1500);
        }
        // Re-read from the server rather than trusting the request: the camera
        // clamps to its own limits, so the applied value can differ from what
        // was asked. Echoing the request back is how the controls end up
        // claiming a setting the sensor never took.
        //
        // NOT awaited. This is a reconciliation, not a precondition: awaiting it
        // made every slider change two serial round trips, which is where the
        // "~500ms" lag actually came from -- the debounce was only 120ms. The
        // POST already returned, so the control has settled; this only corrects
        // the displayed numbers if the camera clamped, and a later change
        // supersedes it. Coalesced so a fast drag cannot stack requests.
        scheduleCameraInfoRefresh();
      } catch (e) {
        setMsg(els.camStatus, e.message, "err");
        toast(`Camera ${setting}: ${e.message}`, "err");
      }
    }

    function schedule(value) {
      // Trailing edge: only the last value of a drag is sent, and the pending
      // timer is replaced rather than stacked, so a fast drag cannot queue
      // hundreds of writes behind the operator's hand.
      clearTimeout(camTimers[setting]);
      camTimers[setting] = setTimeout(() => applyLive(value, {quiet: true}), CAM_LIVE_APPLY_MS);
    }

    slider.addEventListener("input", () => {
      num.value = slider.value;
      schedule(slider.value);
    });
    num.addEventListener("input", () => { slider.value = num.value; });
    // `change` (blur/Enter) flushes immediately so a typed value is not left
    // waiting on the debounce, and still reconciles from the server.
    num.addEventListener("change", () => {
      slider.value = num.value;
      clearTimeout(camTimers[setting]);
      applyLive(num.value);
    });
  });

  async function loadCameraInfo({ skip = null } = {}) {
    try {
      const d = await api("GET", "/api/camera/info");
      els.camDevice.textContent = `${d.device || "no camera"}`;
      const vals = { exposure: d.exposure, gain: d.gain, width: d.width, height: d.height };
      // Bounds come from the device, not from constants in the markup: the
      // exposure range is whatever this camera's ExposureTime node reports
      // (19us..10s here). Hardcoding a range in the HTML meant the control
      // could offer settings the sensor would refuse.
      const bounds = {
        exposure: [d.exposure_min, d.exposure_max],
        gain: [0, 100],           // gain is a percentage, always 0-100
      };
      document.querySelectorAll(".cam-row").forEach(row => {
        const s = row.dataset.setting;
        if (bounds[s]) {
          const [lo, hi] = bounds[s];
          row.querySelectorAll(".cam-slider, .cam-num").forEach(el => {
            if (lo != null) el.min = lo;
            if (hi != null) el.max = hi;
          });
        }
        // `skip` is the control the caller just wrote. Writing the server's value
        // back into it is right when it CLAMPED the request, but wrong while the
        // operator is still dragging: the poll would fight the thumb and the
        // slider would snap back under their hand.
        if (vals[s] != null && s !== skip) {
          row.querySelector(".cam-slider").value = vals[s];
          row.querySelector(".cam-num").value = vals[s];
        }
      });
    } catch (e) {}
  }

  // ── Optics: magnification and its µm/px ──────────────────
  // A system setting kept in the root config.json by /api/optics. The pencil
  // edits the calibration of the magnification currently selected.
  let optics = null;
  function renderOptics() {
    if (!optics) return;
    $("cam-mag").value = optics.magnification;
    const v = optics.um_per_px[optics.magnification];
    const el = $("cam-mag-scale");
    el.textContent = v == null ? "not calibrated" : `${+v.toPrecision(6)} µm/px`;
    el.classList.toggle("unset", v == null);
    try { redrawCanvas(); } catch (e) {}  // ruler labels use this calibration
  }
  async function loadOptics() {
    try { optics = await api("GET", "/api/optics"); renderOptics(); } catch (e) {}
  }
  async function saveOptics(body) {
    try {
      optics = await api("POST", "/api/optics", body);
      renderOptics();
      return true;
    } catch (e) {
      toast(`Magnification: ${e.message}`, "err");
      renderOptics();
      return false;
    }
  }
  function magEditing() { return !$("cam-mag-input").hidden; }
  function magEdit(on) {
    const input = $("cam-mag-input");
    input.hidden = !on;
    $("cam-mag-scale").hidden = on;
    if (on) {
      const v = optics && optics.um_per_px[optics.magnification];
      input.value = v == null ? "" : v;
      input.focus();
      input.select();
    }
  }
  async function magCommit() {
    if (!magEditing() || !optics) return;
    const raw = $("cam-mag-input").value.trim();
    const mag = optics.magnification;
    const v = raw === "" ? null : +raw;
    if (v !== null && !(v > 0)) { toast("µm/px must be greater than 0", "err"); return; }
    magEdit(false);
    if (v === optics.um_per_px[mag]) return;
    if (await saveOptics({ um_per_px: { [mag]: v } })) {
      toast(v == null ? `${mag} calibration cleared` : `${mag}: ${v} µm/px saved`, "ok");
    }
  }
  $("cam-mag").addEventListener("change", (e) => {
    magEdit(false);
    saveOptics({ magnification: e.target.value });
  });
  $("btn-mag-edit").addEventListener("click", () => {
    if (magEditing()) magCommit(); else magEdit(true);
  });
  $("cam-mag-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); magCommit(); }
    else if (e.key === "Escape") { e.preventDefault(); magEdit(false); }
  });
  // Clicking the pencil also blurs the input; let the click do the commit.
  $("cam-mag-input").addEventListener("blur", (e) => {
    if (e.relatedTarget === $("btn-mag-edit")) return;
    magCommit();
  });

// ── stage (Qt control view) ──────────────────────────────
  let stageBuilt = false;
  function renderStage(stage) {
    if (!stage) return;
    stageLast = stage;
    if (stageBuilt) {
      // P24: update the live values in place. This branch used to look for a
      // [data-stage-pos] wrapper that the P24 rebuild removed, so after the
      // first render NOTHING in the stage pane ever updated again , the values
      // were frozen at whatever they were when the pane was built.
      for (const ax of ["x", "y", "z"]) {
        const wrap = els.stageControls.querySelector(`.stage-axis[data-ax="${ax}"]`);
        if (!wrap) continue;
        const actualElement = wrap.querySelector(`.stage-actual[data-stage-actual="${ax}"]`);
        if (actualElement) {
          actualElement.textContent = stage[ax] == null ? "n/a" : stageShow(stage[ax]);
        }
        // The setpoint is the operator's input, so only write to it when they
        // are not editing it. Overwriting a field mid-keystroke is worse than
        // showing a value that is a moment stale.
        const sp = wrap.querySelector(".st-setpoint");
        if (sp && document.activeElement !== sp) {
          const next = stageShow(stage.desired?.[ax] ?? 0);
          if (sp.value !== next) sp.value = next;
        }
      }
      return;
    }
    // P24: rebuilt as a real grid. The old markup was two flex rows with the
    // button group pushed away by margin-left:auto, so −/+/MoveTo/Zero floated
    // at the far right with a variable gap depending on how wide the position
    // readouts happened to be, and Step/Target/Speed/Accel wrapped at their own
    // pace. Nothing lined up between X, Y and Z.
    //
    // Now: a fixed label column so every control starts at the same x, one
    // shared grid template for all three axes, and a per-axis Zero in the same
    // column as everything else. Stop and Zero All sit above, applying to every
    // axis at once.
    let html = `<div class="stage-global">
      <button class="btn btn-sm btn-stop" data-stage-stop-all title="Stop motion on all axes (firmware stop)">Stop</button>
      <button class="btn btn-sm" data-stage-zero-all title="Make the current position 0 on every axis (re-origin, no motion)">Zero All</button>
      <button class="btn btn-sm" data-stage-max title="Speed and accel to ${STAGE_MAX} on every axis">Max speed</button>
      <span class="subtle stage-global-note">Stop uses the firmware stop; it is not "speed 0"</span>
      <span class="stage-unit" role="group" title="Units for Actual, Setpoint and Step. In µm, what you type snaps to the nearest whole step. Speed and accel stay in steps.">
        <button class="btn btn-sm${stageUnit === "steps" ? " active" : ""}" data-stage-unit="steps">steps</button><button class="btn btn-sm${stageUnit === "um" ? " active" : ""}" data-stage-unit="um">µm</button>
      </span>
    </div>`;
    for (const ax of ["x", "y", "z"]) {
      const cfg = stage.settings?.[ax] || {};
      const step = Number(cfg.stepsize ?? stageStep ?? 100);
      const act = stage[ax] == null ? "" : stageShow(stage[ax]);
      html += `<div class="stage-axis" data-ax="${ax}">
        <div class="stage-row">
          <span class="stage-label ax-name">${ax.toUpperCase()}</span>
          <div class="stage-cell act"><span class="stage-tag">Actual</span>
            <span class="stage-actual" data-stage-actual="${ax}" role="status"
              aria-label="${ax.toUpperCase()} actual position">${act || "n/a"}</span></div>
          <label class="stage-cell sp"><span class="stage-tag">Setpoint</span>
            <input type="number" class="stage-value desired st-setpoint" data-stage-desired="${ax}"
              value="${stageShow(stage.desired?.[ax] ?? 0)}" step="any"
              aria-label="${ax.toUpperCase()} setpoint in ${stageUnitName()}" /></label>
          <div class="stage-cell stage-jog">
            <button class="btn btn-sm" data-ax="${ax}" data-jog="-1" aria-label="Step ${ax.toUpperCase()} back">&minus;</button>
            <button class="btn btn-sm" data-ax="${ax}" data-jog="1" aria-label="Step ${ax.toUpperCase()} forward">+</button>
          </div>
          <label class="stage-cell by"><span class="stage-tag">${stageUnit === "um" ? "Step µm" : "Steps"}</span>
            <input type="number" class="st-step" value="${stageUnit === "um" ? stageShow(step) : step}" step="any"
              aria-label="${ax.toUpperCase()} step size in ${stageUnitName()}" /></label>
          <label class="stage-cell vel"><span class="stage-tag">Speed</span>
            <input type="number" class="st-speed" value="${Number(cfg.speed ?? 1000)}" aria-label="${ax.toUpperCase()} speed" /></label>
          <label class="stage-cell acc"><span class="stage-tag">Accel</span>
            <input type="number" class="st-accel" value="${Number(cfg.accel ?? 500)}" aria-label="${ax.toUpperCase()} acceleration" /></label>
          <div class="stage-cell stage-actions">
            <button class="btn btn-sm st-apply" data-ax="${ax}"
              title="Move ${ax.toUpperCase()} to the setpoint and apply its speed and accel">Apply</button>
            <button class="btn btn-sm st-applyall" data-ax="${ax}"
              title="Copy ${ax.toUpperCase()} speed, accel and step to every axis">Apply to all</button>
            <button class="btn btn-sm" data-ax="${ax}" data-zero="1" title="Move ${ax.toUpperCase()} to 0 (this moves the stage; Zero All re-origins instead)">Zero</button>
          </div>
        </div>
      </div>`;
    }
    html += `<div id="stage-foot"><span class="subtle">Per-axis Zero on the right · keys: W/A/S/D · Space/Shift (z)</span></div>`;
    els.stageControls.innerHTML = html;
    stageBuilt = true;
    els.stageControls.querySelectorAll("[data-stage-unit]").forEach(b =>
      b.addEventListener("click", () => setStageUnit(b.dataset.stageUnit)));
    // µm mode: what was typed becomes the nearest position the stage can reach.
    els.stageControls.querySelectorAll(".st-setpoint, .st-step").forEach(inp =>
      inp.addEventListener("change", () => {
        if (stageUnit === "um" && inp.value !== "" && Number.isFinite(+inp.value))
          inp.value = stageShow(stageRead(inp.value));
      }));
    // P24: the jog buttons read the Steps box AT CLICK TIME. They used to carry a
    // data-d baked in when the row was rendered, so editing Steps did nothing ,
    // the buttons still moved by the value the server last reported, which is
    // exactly the "there is no step size I can set" symptom.
    els.stageControls.querySelectorAll("[data-jog]").forEach(b =>
      b.addEventListener("click", () => {
        const axis = b.dataset.ax;
        const wrap = els.stageControls.querySelector(`.stage-axis[data-ax="${axis}"]`);
        const step = stageRead(wrap.querySelector(".st-step").value);
        if (!Number.isFinite(step) || step === 0) {
          toast("Set a non-zero step first", "err");
          return;
        }
        wsSend({ command: "move_rel", axis, delta: step * Number(b.dataset.jog) });
      }));
    els.stageControls.querySelectorAll("[data-zero]").forEach(b =>
      b.addEventListener("click", () => wsSend({ command: "stage_zero", axis: b.dataset.ax })));
    // P24: Apply to all , push this axis's speed/accel to x, y and z. The
    // stage is symmetric in the way that matters here (same mechanics, same
    // travel per unit), so a shared setting is the common case and setting the
    // three axes one at a time is the tedious one.
    els.stageControls.querySelectorAll(".st-applyall").forEach(b =>
      b.addEventListener("click", async () => {
        const ax = b.dataset.ax;
        const wrap = els.stageControls.querySelector(`.stage-axis[data-ax="${ax}"]`);
        // Steps travels with speed/accel: the -/+ pair jogs by it, so copying
        // speed to every axis but leaving a different step behind would make the
        // axes behave differently despite identical settings.
        const body = { axis: ax,
          speed: +wrap.querySelector(".st-speed").value || undefined,
          accel: +wrap.querySelector(".st-accel").value || undefined,
          stepsize: stageRead(wrap.querySelector(".st-step").value) || undefined };
        try {
          // Sequential, not Promise.all: each call is a round trip to the
          // microcontroller over a serial line, and three at once would
          // interleave the commands on that line.
          for (const target of ["x", "y", "z"]) {
            await api("POST", "/api/stage/settings", { ...body, axis: target });
          }
          // Reflect the copied values in the other two rows, so the form does
          // not claim X=1000 while the controller is running 500 everywhere.
          for (const target of ["x", "y", "z"]) {
            const w = els.stageControls.querySelector(`.stage-axis[data-ax="${target}"]`);
            if (!w) continue;
            if (body.speed) w.querySelector(".st-speed").value = body.speed;
            if (body.accel) w.querySelector(".st-accel").value = body.accel;
            if (body.stepsize) w.querySelector(".st-step").value = stageUnit === "um" ? stageShow(body.stepsize) : body.stepsize;
          }
          toast(`${ax.toUpperCase()} speed/accel applied to all axes`, "ok");
        } catch (e) { toast(`Apply to all: ${e.message}`, "err"); }
      }));
    els.stageControls.querySelector("[data-stage-max]").addEventListener("click", async () => {
      try {
        for (const axis of ["x", "y", "z"]) await api("POST", "/api/stage/settings", { axis, speed: STAGE_MAX, accel: STAGE_MAX });
        toast(`Stage speed and accel: ${STAGE_MAX}`, "ok");
      } catch (e) { toast(e.message, "err"); }
      loadStageSettings();
    });
    // P24: global Stop / Zero All. Stop is its own endpoint because the
    // firmware stop is a real abort, not a commanded speed of 0.
    els.stageControls.querySelectorAll("[data-stage-stop-all]").forEach(b =>
      b.addEventListener("click", () =>
        api("POST", "/api/stage/stop?axis=all")
          .then(() => toast("Stopped all axes", "ok"))
          .catch(e => toast(`Stop: ${e.message}`, "err"))));
    els.stageControls.querySelectorAll("[data-stage-zero-all]").forEach(b =>
      b.addEventListener("click", () =>
        api("POST", "/api/stage/zero?axis=all")
          .then(() => toast("Zeroed all axes", "ok"))
          .catch(e => toast(`Zero all: ${e.message}`, "err"))));

    // P24: ONE Apply does both jobs. There used to be a "Set" button (mine, not
    // yours) that only committed speed/accel and a separate Move To that only
    // moved , so "type a target, press Apply, nothing happens" was the honest
    // result of pressing the wrong one of two same-sounding buttons. Setpoint
    // and Move To were the same value under two names anyway.
    els.stageControls.querySelectorAll(".st-apply").forEach(b =>
      b.addEventListener("click", async () => {
        const axis = b.dataset.ax;
        const wrap = els.stageControls.querySelector(`.stage-axis[data-ax="${axis}"]`);
        const target = wrap.querySelector(".st-setpoint").value;
        const body = { axis,
          speed: +wrap.querySelector(".st-speed").value || undefined,
          accel: +wrap.querySelector(".st-accel").value || undefined,
          stepsize: stageRead(wrap.querySelector(".st-step").value) || undefined };
        // Settings first: the move must not start at a speed the operator just
        // changed, and a failed settings call should abort before motion starts.
        try {
          await api("POST", "/api/stage/settings", body);
          if (body.stepsize) stageStep = body.stepsize;
        } catch (e) { toast(`Stage settings: ${e.message}`, "err"); return; }
        if (target !== "") {
          const steps = stageRead(target);
          try {
            await api("POST", `/api/stage/move_abs?axis=${axis}&value=${steps}`);
            toast(`Stage ${axis.toUpperCase()} -> ${stageShow(steps)} ${stageUnitName()}`, "ok");
          } catch (e) { toast(`Stage move: ${e.message}`, "err"); return; }
        } else {
          toast(`Stage ${axis.toUpperCase()} settings applied`, "ok");
        }
      }));
  }

  // Switching units rebuilds the pane from the last known state, so every
  // field is redrawn in the new unit from its value in steps.
  function setStageUnit(unit) {
    if (unit === stageUnit) return;
    stageUnit = unit;
    try { localStorage.setItem("maldi.stageUnit", unit); } catch (e) { /* per-viewer */ }
    stageBuilt = false;
    if (stageLast) renderStage(stageLast);
    loadStageSettings();
  }

  let stageSettingsCache = { x: {}, y: {}, z: {} };
  async function loadStageSettings() {
    try {
      const d = await api("GET", "/api/stage");
      const s = d.settings || {};
      stageSettingsCache = s;      // the P10 stage settings dialog reads this
      for (const ax of ["x", "y", "z"]) {
        const wrap = els.stageControls.querySelector(`.stage-axis[data-ax="${ax}"]`);
        if (!wrap || !s[ax]) continue;
        const cfg = s[ax];
        const speed = wrap.querySelector(".st-speed"), accel = wrap.querySelector(".st-accel"), step = wrap.querySelector(".st-step");
        if (speed.value === "" || document.activeElement !== speed) speed.value = cfg.speed ?? 1000;
        if (accel.value === "" || document.activeElement !== accel) accel.value = cfg.accel ?? 500;
        if (step.value === "" || document.activeElement !== step)
          step.value = stageUnit === "um" ? stageShow(cfg.stepsize ?? 100) : cfg.stepsize ?? 100;
        if (cfg.stepsize) stageStep = Number(cfg.stepsize);
        // P24: Setpoint is a normal editable input now, so do NOT clobber it on
        // every state tick , the operator may be mid-edit, and overwriting a
        // half-typed 12. with 0 is the classic form-reset bug. Only fill it
        // while it is not focused AND it is empty.
        const sp = wrap.querySelector(".st-setpoint");
        if (sp && sp.value === "" && document.activeElement !== sp) {
          sp.value = stageShow(d.desired?.[ax] ?? 0);
        }
      }
    } catch (e) {}
  }

  // ── P21: recording ──────────────────────────────────────────
  // A recording is a folder with two videos. Stop is asynchronous on the server
  // (it drains the spool), so the Record button stays disabled until the drain
  // finishes , starting a second session mid-write is how files used to mix.
  // Keys are the element ids, which are hyphenated. They used to be written
  // with underscores (rec_enc), so $(id) found nothing, encoderSettings() sent
  // only the two AQ flags, and the server's defaults (hevc_nvenc) silently
  // replaced whatever the operator picked -- fatal on a machine without NVENC.
  const REC_FIELDS = {
    "rec-enc": "encoder", "rec-preset": "preset", "rec-tune": "tune",
    "rec-rc": "rate_control", "rec-cq": "cq", "rec-gop": "gop", "rec-bf": "bframes",
    "rec-multipass": "multipass", "rec-depth": "bit_depth",
  };
  function encoderSettings() {
    const s = {};
    for (const [id, key] of Object.entries(REC_FIELDS)) {
      const el = $(id);
      if (!el) continue;
      s[key] = el.type === "checkbox" ? el.checked
             : ["cq", "gop", "bframes"].includes(key) ? Number(el.value) : el.value;
    }
    s.spatial_aq = $("rec-spatial-aq") ? $("rec-spatial-aq").checked : true;
    s.temporal_aq = $("rec-temporal-aq") ? $("rec-temporal-aq").checked : true;
    return s;
  }
  async function loadEncoderInfo() {
    try {
      const info = await api("GET", "/api/record/encoder-info");
      const sel = $("rec-enc");
      if (sel && !sel.options.length) {
        sel.innerHTML = Object.entries(info.encoders)
          .map(([k, v]) => `<option value="${k}">${v.label}</option>`).join("");
        for (const [id, values] of [["rec-preset", info.presets], ["rec-tune", info.tunes],
                                    ["rec-rc", info.rate_controls],
                                    ["rec-multipass", info.multipass],
                                    ["rec-depth", info.bit_depths]]) {
          const el = $(id);
          if (el) el.innerHTML = values.map(v => `<option value="${v}">${v}</option>`).join("");
        }
        const d = info.defaults;
        for (const [id, key] of Object.entries(REC_FIELDS)) {
          const el = $(id);
          if (el && d[key] !== undefined) el.value = d[key];
        }
        // The default is NVENC; on a machine without it, start on the software
        // encoder instead of a choice that cannot run.
        if (!info.nvenc_available && /_nvenc$/.test(sel.value)) sel.value = "libx264";
      }
      if (!info.nvenc_available) {
        const n = $("rec-nvenc-note");
        if (n) { n.textContent = "NVENC not available on this machine , it will not be used."; n.hidden = false; }
      }
    } catch (e) { /* the panel just keeps its markup defaults */ }
  }
  $("btn-test-encode")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget, label = btn.textContent;
    btn.disabled = true; btn.textContent = "Testing…";
    try {
      const r = await api("POST", "/api/record/test-encode",
                           { encoder_settings: encoderSettings() });
      setMsg($("rec-status"), r.ok ? `${r.encoder} OK (${r.bytes} bytes)`
                                    : `${r.encoder} FAILED: ${r.error || "?"}`, r.ok ? "ok" : "err");
    } catch (err) { setMsg($("rec-status"), `Test encode: ${err.message}`, "err"); }
    btn.disabled = false; btn.textContent = label;
  });

  // Output folder: remembered per browser, and picked with the server's native
  // dialog (the files are written by the server, so only it can name a folder
  // it can open). Typing a path always works, which is the fallback when the
  // server has no display for a dialog.
  try { $("rec-dir").value = localStorage.getItem("maldi.recDir") || ""; } catch (e) { /* default */ }
  $("rec-dir").addEventListener("input", () => {
    try { localStorage.setItem("maldi.recDir", $("rec-dir").value.trim()); } catch (e) { /* per-viewer */ }
  });
  $("btn-rec-dir").addEventListener("click", async () => {
    try {
      const r = await api("POST", "/api/pick-dir", { start: $("rec-dir").value.trim() });
      if (r.path) {
        $("rec-dir").value = r.path;
        $("rec-dir").dispatchEvent(new Event("input"));
      }
    } catch (e) { toast(`${e.message}`, "err"); $("rec-dir").focus(); }
  });
  els.btnRecord.addEventListener("click", async () => {
    try {
      const body = { fps: +els.recFps.value || 30,
                     bit_depth: +($("cam-bitdepth").value || 8),
                     save_raw: $("rec-save-raw") ? $("rec-save-raw").checked : true,
                     draw_roi: $("rec-draw-roi") ? $("rec-draw-roi").checked : true,
                     overlay_scale: overlayScale(),
                     encoder_settings: encoderSettings() };
      if (els.recLocation.value.trim()) body.save_location = els.recLocation.value.trim();
      const dir = $("rec-dir").value.trim();
      if (dir) body.output_dir = dir;
      const r = await api("POST", "/api/record/start", body);
      toast(`Recording to ${r.session.split(/[\\/]/).pop()}/`, "ok");
    } catch (e) { toast(`Record: ${e.message}`, "err"); }
  });
  els.btnStopRecord.addEventListener("click", async () => {
    // Say what is happening rather than freezing the button: the server is
    // finishing the frames already captured, and that takes real time.
    els.btnStopRecord.disabled = true;
    els.recordStatus.textContent = "Encoding captured frames…";
    // (the poll below replaces this within 500 ms with the real remaining count)
    try {
      const r = await api("POST", "/api/record/stop", {});
      // A failed recording must not read as "lossless". The server reports
      // ok:false plus the encoder's own error when an output wrote nothing,
      // which is exactly the case that used to produce zero-byte .mkv files
      // while this line cheerfully claimed success.
      if (r.ok === false || (r.failures && Object.keys(r.failures).length)) {
        els.recordStatus.textContent = `FAILED — ${r.error || "no video written"}`;
        toast(`Recording failed: ${r.error || "no video written"}`, "err");
        return;
      }
      const lost = Object.values(r.outputs || {}).reduce((a, s) => a + (s.dropped || 0), 0)
      // PHASE 1: `lost` counted ONLY the savers' own disk-cap drops, which never
      // fire in practice. The frames actually lost are the ones the recorder
      // FEED refused when it hit its byte bound, reported as `feeds_refused`.
      // A session that refused 14257 of 19243 frames printed "no frames dropped"
      // because this number was never consulted.
      const refused = r.feeds_refused || 0;
      const totalLost = lost + refused;
      // "no loss" here means no frames DROPPED. Whether the pixels survived is a
      // different question, answered per output by s.lossless: an nvenc
      // processed.mkv drops no frames and is still lossy. Saying only "lossless"
      // made a cq-19 HEVC file look like a science copy.
      const lossy = Object.entries(r.outputs || {})
        .filter(([, s]) => s.lossless === false).map(([n]) => n);
      els.recordStatus.textContent = totalLost
        ? `saved ${r.frames} frames , ${totalLost} DROPPED`
             + (refused ? ` (${refused} refused at the recorder feed)` : "")
        : `saved ${r.frames} frames, no frames dropped`
           + (lossy.length ? ` (${lossy.join(", ")} lossy)` : ", bit-exact");
      if (r.session) els.recordStatus.textContent += ` → ${r.session.split("\\").pop()}`;
      toast(totalLost ? `Saved ${r.frames} frames, ${totalLost} dropped`
                 : `Saved ${r.frames} frames , no frames dropped`
                   + (lossy.length ? ` (${lossy.join(", ")} lossy)` : ""),
           totalLost ? "err" : "ok");
    } catch (e) {
      els.recordStatus.textContent = `Stop failed: ${e.message}`;
      toast(`Stop: ${e.message}`, "err");
    } finally { els.btnStopRecord.disabled = false; }
  });

  // P21: keep Record disabled while a previous session is still encoding, and
  // show the backlog. Without this the operator could start a second recording
  // into a session folder that had not been finalised yet.
  function syncRecordState(s) {
    const draining = !!(s && s.record_draining);
    if (els.btnRecord) {
      els.btnRecord.disabled = !!(s && (s.recording || draining));
      els.btnRecord.textContent = draining ? "Encoding…" : "Record";
    }
    if (draining && els.recordStatus) {
      // PHASE 1: this number is frames OUTSTANDING -- still in the recorder
      // feeds or still in a spool waiting for ffmpeg -- not "captured frames",
      // which is the opposite quantity and is what this label used to claim.
      // It rises for a while after Stop for a real reason: the producers have
      // stopped but the recording thread is still moving frames out of the
      // feeds into the spools. Both numbers are shown so the direction is
      // unambiguous.
      const remaining = s.record_backlog || 0;
      const captured = s.record_captured || 0;
      els.recordStatus.textContent =
        `Encoding — ${remaining} frames remaining of ${captured} captured…`;
    }
  }

  // ── P9: script editor (CodeMirror over the existing textarea) ──
  // The <textarea> stays in the DOM as the fallback. If the vendored CodeMirror
  // assets fail to load, every get/set below still works and the Scripts tab
  // stays usable , the editor is an enhancement, never a dependency.
  let scriptCM = null;
  function initScriptEditor() {
    if (typeof CodeMirror === "undefined") return;
    scriptCM = CodeMirror.fromTextArea(els.scriptEditor, {
      mode: { name: "javascript", json: true },
      lineNumbers: true,
      lineWrapping: true,
      tabSize: 2,
      indentUnit: 2,
      gutters: ["CodeMirror-linenumbers", "CodeMirror-lint-markers"],
      lint: { getAnnotations: lintScript, lintOnChange: true },
      // Ctrl/Cmd-S saves the script. The browser's own Save would save the
      // page, which is never what the operator means here.
      extraKeys: { "Ctrl-S": () => $("btn-script-save").click(), "Cmd-S": () => $("btn-script-save").click() },
    });
    if (CodeMirror.showHint) {
      scriptCM.on("inputRead", (cm, change) => {
        if (/[A-Za-z0-9_]$/.test(change.text[0] || ""))
          cm.showHint({ hint: scriptVarHint, completeSingle: false });
      });
    }
    scriptCM.on("change", syncScriptRun);
    // Handle for tools/phase9_script_editor_check.py. Seeding a document
    // through the real lint pipeline is the only way to assert the annotations
    // without fighting CodeMirror's auto-close brackets on synthetic typing.
    window.MALDI_SCRIPT_EDITOR = scriptCM;
    // P24: the flash predicates decide what the operator sees on a detection,
    // and they are otherwise unreachable from a browser check because the whole
    // app is inside one IIFE. Exposing them makes "does a rising edge actually
    // light the gate" testable instead of a reading of the source. Read-only
    // helpers over existing state; they set nothing.
    window.MALDI_FLASH = {
      tracker: trackerIsFlashing,
      gate: gateIsFlashing,
      // Drive a pulse the way the websocket handler does, so a check can put the
      // app in a detection state and look at the rendered colour.
      pulse(name, edge, gate) {
        trackerPulses.set(name, { edge, gate: gate || null, started: performance.now() });
      },
    };
  }
  function scriptText() { return scriptCM ? scriptCM.getValue() : els.scriptEditor.value; }
  function setScriptText(text) {
    if (scriptCM) { scriptCM.setValue(text); scriptCM.clearHistory(); }
    else els.scriptEditor.value = text;
  }
  function focusScript() { if (scriptCM) scriptCM.focus(); else els.scriptEditor.focus(); }

  // ── P9: lint (JSON syntax + unknown command names) ────────
  // Client-side only, for feedback while typing. The server stays the
  // authority , PUT /api/scripts/{name} re-validates every command , so a
  // linter miss can never let a bad script run.
  function levenshtein(a, b) {
    let prev = Array.from({ length: b.length + 1 }, (_, j) => j);
    for (let i = 1; i <= a.length; i++) {
      let last = prev[0];               // diagonal: prev row, column j-1
      prev[0] = i;
      for (let j = 1; j <= b.length; j++) {
        const tmp = prev[j];            // still the previous row's value at j
        prev[j] = Math.min(prev[j] + 1, prev[j - 1] + 1, last + (a[i - 1] === b[j - 1] ? 0 : 1));
        last = tmp;
      }
    }
    return prev[b.length];
  }
  // Mirrors the server's difflib hint (commands._suggest) closely enough for a
  // tooltip: same normalised edit distance, slightly stricter cutoff.
  function suggestCommand(name) {
    let best = null, bestRatio = 0;
    for (const c of commandCatalog) {
      const ratio = 1 - levenshtein(name, c.name) / Math.max(name.length, c.name.length, 1);
      if (ratio > bestRatio) { bestRatio = ratio; best = c.name; }
    }
    return bestRatio >= 0.6 ? best : null;
  }
  function jsonErrorIndex(message, text) {
    const pos = /position (\d+)/.exec(message);          // V8
    if (pos) return Math.min(+pos[1], text.length);
    const lc = /line (\d+) column (\d+)/.exec(message);   // SpiderMonkey
    if (lc) {
      const line = +lc[1] - 1, ch = +lc[2] - 1;
      return Math.min(text.split("\n").slice(0, line).reduce((n, l) => n + l.length + 1, 0) + ch, text.length);
    }
    return 0;
  }
  // ── script variables ──────────────────────────────────────
  // The editor shows a variable as a bare name (pressure: P). On disk it is the
  // string "$P", so script files stay valid JSON. varsToDisk is the one place
  // that knows the difference: Save, the linter and the hint all go through it.
  // -> { text, vars: [{name, at}], back(i) } ; `at` and back() are editor offsets.
  function varsToDisk(text) {
    let out = "", i = 0;
    const vars = [], starts = [];
    while (i < text.length) {
      const ch = text[i];
      let j = i + 1;
      if (ch === '"') {
        while (j < text.length && text[j] !== '"') j += text[j] === "\\" ? 2 : 1;
        j = Math.min(j + 1, text.length);
        out += text.slice(i, j);
      } else if (/[0-9.\-+]/.test(ch)) {
        while (j < text.length && /[0-9.eE+\-]/.test(text[j])) j++;
        out += text.slice(i, j);
      } else if (/[A-Za-z_]/.test(ch)) {
        while (j < text.length && /[A-Za-z0-9_]/.test(text[j])) j++;
        const word = text.slice(i, j);
        if (word === "true" || word === "false" || word === "null") out += word;
        else { vars.push({ name: word, at: i }); starts.push(out.length); out += `"$${word}"`; }
      } else out += ch;
      i = j;
    }
    // Each variable adds `"$` before and `"` after its name.
    const back = idx => idx - starts.reduce((n, s) => n + (idx > s + 1 ? 2 : 0), 0)
                            - starts.reduce((n, s, k) => n + (idx > s + 2 + vars[k].name.length ? 1 : 0), 0);
    return { text: out, vars, back };
  }
  function varsToEditor(json) { return json.replace(/"\$([A-Za-z_][A-Za-z0-9_]*)"/g, "$1"); }
  function scriptVarNames(text) { return [...new Set(varsToDisk(text).vars.map(v => v.name))]; }

  // Offer the document's other variables while one is being typed, so the same
  // name is reused rather than nearly reused.
  function scriptVarHint(cm) {
    const cur = cm.getCursor(), line = cm.getLine(cur.line);
    let s = cur.ch;
    while (s > 0 && /[A-Za-z0-9_]/.test(line[s - 1])) s--;
    const prefix = line.slice(s, cur.ch);
    if (!/^[A-Za-z_]/.test(prefix)) return null;
    if ((line.slice(0, s).replace(/\\"/g, "").match(/"/g) || []).length % 2) return null;  // inside a string
    const here = cm.indexFromPos({ line: cur.line, ch: s });
    const names = new Set(varsToDisk(cm.getValue()).vars.filter(v => v.at !== here).map(v => v.name));
    const list = [...names].filter(n => n.startsWith(prefix) && n !== prefix).sort();
    return list.length ? { list, from: { line: cur.line, ch: s }, to: cur } : null;
  }

  function lintScript(text, _opts, cm) {
    if (!text.trim()) return [];
    let data;
    const conv = varsToDisk(text);
    try { data = JSON.parse(conv.text); }
    catch (e) {
      const at = cm.posFromIndex(conv.back(jsonErrorIndex(e.message, conv.text)));
      return [{ message: e.message.replace(/^JSON\.parse:\s*/, ""), severity: "error",
                from: at, to: { line: at.line, ch: at.ch + 1 } }];
    }
    if (!Array.isArray(data))
      return [{ message: "Script must be a JSON array of commands", severity: "error",
                from: { line: 0, ch: 0 }, to: cm.posFromIndex(text.length) }];
    // No registry yet means /api/commands has not answered. Reporting every
    // command as unknown here would be a lie, so say nothing.
    if (!commandCatalog.length) return [];
    const notes = [];
    let searchFrom = 0;
    for (const cmd of data) {
      if (!cmd || typeof cmd !== "object" || Array.isArray(cmd)) continue;
      for (const name of Object.keys(cmd)) {
        const idx = text.indexOf(`"${name}"`, searchFrom);
        if (idx >= 0) searchFrom = idx + 1;
        if (name === "non_programmable_variables" || commandCatalog.some(c => c.name === name)) continue;
        const hint = suggestCommand(name);
        notes.push({
          message: `Unknown command "${name}"` + (hint ? `. Did you mean "${hint}"?` : ""),
          severity: "error",
          from: idx >= 0 ? cm.posFromIndex(idx) : { line: 0, ch: 0 },
          to: idx >= 0 ? cm.posFromIndex(idx + name.length + 2) : { line: 0, ch: 1 },
        });
      }
    }
    return notes;
  }

  // Insert a command example where the cursor is. A raw splice at the cursor
  // can break the JSON (a cursor just inside an element's closing brace would
  // push a second object into the first), so the position is snapped to the
  // nearest boundary BETWEEN the array's commands: a cursor inside a command
  // inserts after it, a cursor between two commands inserts exactly there, one
  // before the first inserts at the top, one past the end appends.
  function topLevelCommands(text) {
    let i = 0;
    while (i < text.length && /\s/.test(text[i])) i++;
    if (text[i] !== "[") return null;
    const open = i;
    const elems = [];
    let depth = 0, inStr = false, esc = false, start = -1;
    for (; i < text.length; i++) {
      const ch = text[i];
      if (inStr) {
        if (esc) esc = false; else if (ch === "\\") esc = true; else if (ch === '"') inStr = false;
        continue;
      }
      if (ch === '"') { if (depth === 1 && start < 0) start = i; inStr = true; continue; }
      if (ch === "[" || ch === "{") { if (depth === 1 && start < 0) start = i; depth++; continue; }
      if (ch === "]" || ch === "}") {
        depth--;
        if (depth === 1 && start >= 0) { elems.push({ s: start, e: i + 1 }); start = -1; }
        if (depth === 0) return { open, close: i, elems };
        continue;
      }
      if (depth === 1) {
        if (ch === ",") start = -1;
        else if (start < 0 && !/\s/.test(ch)) start = i;
      }
    }
    return null;
  }

  // -> {at, insert, caret} to splice into `text`, or {all, caret} to replace it.
  function planCommandInsert(text, cursor, body) {
    if (!text.trim()) { const all = `[\n${body}\n]`; return { all, caret: all.length - 2 }; }
    const arr = topLevelCommands(text);
    if (!arr) return { at: cursor, insert: body.trimStart(), caret: cursor + body.trimStart().length };
    if (!arr.elems.length) {
      const all = `${text.slice(0, arr.open + 1)}\n${body}\n${text.slice(arr.close)}`;
      return { all, caret: arr.open + 1 + 1 + body.length };
    }
    const before = arr.elems.filter(el => el.s < cursor).length;
    if (before === 0) {
      const at = arr.elems[0].s, obj = body.replace(/^ +/, "");
      return { at, insert: `${obj},\n  `, caret: at + obj.length };
    }
    const at = arr.elems[before - 1].e, insert = `,\n${body}`;
    return { at, insert, caret: at + insert.length };
  }

  function insertCommandExample(example) {
    const body = JSON.stringify(example, null, 2).split("\n").map(l => "  " + l).join("\n");
    if (!scriptCM) {
      const ta = els.scriptEditor;
      const plan = planCommandInsert(ta.value, ta.selectionStart ?? ta.value.length, body);
      ta.value = plan.all ?? `${ta.value.slice(0, plan.at)}${plan.insert}${ta.value.slice(plan.at)}`;
      ta.selectionStart = ta.selectionEnd = plan.caret;
      return;
    }
    const text = scriptCM.getValue();
    const plan = planCommandInsert(text, scriptCM.indexFromPos(scriptCM.getCursor("head")), body);
    if (plan.all != null) scriptCM.setValue(plan.all);
    else scriptCM.replaceRange(plan.insert, scriptCM.posFromIndex(plan.at));
    scriptCM.setCursor(scriptCM.posFromIndex(plan.caret));
    focusScript();
  }

  // Command palette for the editor: same registry the Console tab uses, but a
  // click inserts the example into the document instead of the console input.
  function renderScriptPalette() {
    const q = $("script-palette-filter").value.trim().toLowerCase();
    const list = $("script-command-list");
    list.textContent = "";
    for (const c of commandCatalog) {
      if (q && !c.name.includes(q) && !c.summary.toLowerCase().includes(q)) continue;
      const li = document.createElement("li");
      const b = document.createElement("button");
      b.type = "button";
      const nm = document.createElement("strong"); nm.textContent = c.name;
      const sm = document.createElement("small"); sm.textContent = c.summary;
      const ex = document.createElement("code"); ex.textContent = JSON.stringify(c.example);
      b.append(nm, sm, ex);
      b.addEventListener("click", () => insertCommandExample(c.example));
      li.appendChild(b);
      list.appendChild(li);
    }
  }

  // ── scripts ──────────────────────────────────────────────
  async function loadScripts() {
    try {
      const d = await api("GET", "/api/scripts");
      // A script with variables is a template: "~ name" in italics.
      els.scriptsList.innerHTML = d.scripts.map(s => (s.vars || []).length
        ? `<li class="pane-item script-template" data-name="${s.name}" title="Uses variables: ${s.vars.join(", ")}. Runs from Array-wise automatic mode.">~ ${s.name}</li>`
        : `<li class="pane-item" data-name="${s.name}">${s.name}</li>`).join("") || "<li class='pane-item'>none</li>";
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
      setScriptText(varsToEditor(JSON.stringify(d.script, null, 2)));
      setMsg(els.scriptMsg, "");
      syncScriptRun();
    } catch (e) { setMsg(els.scriptMsg, e.message, "err"); }
  }

  // A template cannot run from here: its variables have no values.
  function syncScriptRun() {
    const names = scriptVarNames(scriptText());
    const btn = $("btn-script-run");
    btn.disabled = names.length > 0;
    btn.title = names.length ? `Uses variables (${names.join(", ")}): runs from Array-wise automatic mode` : "";
  }

  $("script-palette-filter").addEventListener("input", renderScriptPalette);
  // Same Ctrl/Cmd-S binding for the textarea fallback path.
  els.scriptEditor.addEventListener("keydown", e => {
    if ((e.ctrlKey || e.metaKey) && e.key === "s") { e.preventDefault(); $("btn-script-save").click(); }
  });

  $("btn-new-script").addEventListener("click", () => {
    els.scriptsList.querySelectorAll(".selected").forEach(x => x.classList.remove("selected"));
    els.scriptName.value = "";
    setScriptText("[]");
    setMsg(els.scriptMsg, "New script , set a name and Save");
  });

  // Save parses what the EDITOR holds, not the textarea: with CodeMirror the
  // textarea is a stale mirror unless we copy first. Invalid JSON is refused
  // here with the same message the linter shows, so the button is never the
  // only place a typo surfaces.
  $("btn-script-save").addEventListener("click", async () => {
    const name = els.scriptName.value.trim();
    if (!name) return setMsg(els.scriptMsg, "Name required", "err");
    const text = scriptText();
    let commands;
    try { commands = JSON.parse(varsToDisk(text).text); }
    catch (e) { return setMsg(els.scriptMsg, `Invalid JSON: ${e.message}`, "err"); }
    try {
      await api("PUT", `/api/scripts/${name}`, { commands });
      setMsg(els.scriptMsg, "Saved", "ok");
      loadScripts();
      depoRefreshScripts();
      gridRefreshScripts();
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
    if (!name) return;
    const ok = await askConfirm({
      title: "Delete script?",
      body: `"${name}.json" will be removed from the scripts folder. This cannot be undone.`,
      okLabel: "Delete script",
    });
    if (!ok) return;
    try {
      await api("DELETE", `/api/scripts/${name}`);
      els.scriptName.value = ""; setScriptText("");
      loadScripts();
      toast(`Deleted ${name}`, "ok");
    } catch (e) { setMsg(els.scriptMsg, e.message, "err"); }
  });
// ── filters (Qt parity: schema cards + drag-drop order) ──
  let filterDefs = [];
  /* Full-scale value for the ACTIVE bit depth: 255 at 8-bit, 4095 at 12-bit.
     Thresholds, profile values and plot axes are all in native units, so every
     place that maps a grey level onto a pixel needs this rather than a hardcoded
     255 , otherwise a 12-bit trace (0..4095) would be drawn squashed into the
     bottom 6% of the plot and the threshold line would sit above the data. */
  let fullScale = 255;

  function setFullScale(depth) { fullScale = depth === 12 ? 4095 : 255; }

  async function loadFilters() {
    try {
      const d = await api("GET", "/api/filters");
      // P20: keep the local collapse state across a reload. `filterDefs` is
      // replaced wholesale, so without carrying `collapsed` over, every poll
      // would re-expand the cards the operator had just folded away.
      const prev = new Map(filterDefs.map(f => [f.name, f.collapsed]));
      filterDefs = d.filters.map(f => ({ ...f, collapsed: prev.get(f.name) || false }));
      filterOrder = d.order;
      // Scale every plot and spin box to the depth the server is using. Done
      // here because /api/filters is refetched after a depth change, so this is
      // the one place that always sees the new value.
      if (d.bit_depth) setFullScale(d.bit_depth);
      otsuValue = d.otsu_value ?? null;
      renderFilters();
    } catch (e) { console.warn(e); }
  }

  /* P20: per-filter Global/ROI switch. It is greyed out , and forced to Global ,
     when no ROI exists, because "apply to the ROI" with no ROI has no meaning
     and previously meant "the whole frame", silently. */
  /* P20: single place the ROI is recorded. Three paths can change it , drawing
     one, clearing it, and the server restoring a persisted one on startup , and
     each has to do the same three things: repaint the stream overlay, tell the
     scope switches whether they are live, and show the bounds. Setting
     `histRoi` alone (as the draw path used to) left every scope switch greyed
     out while a perfectly good ROI existed. */
  function setRoi(roi) {
    histRoi = roi;
    currentRoi = roi;
    const st = $("roi-state");
    if (st) st.textContent = roi ? `ROI ${roi.join(", ")}` : "No ROI";
    redrawCanvas();
    // P20: clearing the ROI must also clear "roi" scope on the server. Left
    // alone, a filter kept claiming to be ROI-scoped while applying to the whole
    // frame, and then silently became ROI-scoped again the moment a new ROI was
    // drawn , a behaviour change the operator never asked for and never saw.
    //
    // The local scope is updated FIRST and the cards are rendered once, after
    // the promises settle. Rendering before them (as this did) left every card
    // showing a checked, greyed-out "ROI only" box for a filter the server had
    // already put back to global: the UI claimed ROI scoping that no longer
    // existed. Clearing is rare, so a brief wait is not user-visible.
    if (!roi) {
      const wasRoi = filterDefs.filter((f) => f.scope === "roi");
      wasRoi.forEach((f) => { f.scope = "global"; });
      if (els.filterCards && filterDefs.length) renderFilters();
      wasRoi.forEach((f) => api("POST", "/api/filters/set",
        { name: f.name, enabled: f.enabled, params: f.params, scope: "global" })
        .catch(() => {}));
    } else if (els.filterCards && filterDefs.length) {
      // Re-render so each card's ROI checkbox picks up the new availability, and
      // so the greyed-out state clears the moment a region exists.
      renderFilters();
    }
  }

  function scopeSwitch(f) {
    const hasRoi = !!currentRoi;
    const on = (f.scope || "global") === "roi";
    return `<label class="fparam fc-scope" title="${hasRoi
      ? "ROI: apply only inside the region set at the top of this panel"
      : "Set an ROI first , until then this filter applies to the whole frame"}">
      <input type="checkbox" class="fc-scope-box" data-f="${f.name}" ${on ? "checked" : ""}
        ${hasRoi ? "" : "disabled"}/> ROI only</label>`;
  }

  /* P24: the histogram plot, mounted into the Histogram Mask card.
     One canvas, created here and re-parented on every render. The card is
     rebuilt with innerHTML each time, so a canvas declared in the markup would
     be thrown away (and lose its bitmap and listeners) on the first state
     change. Re-parenting the same node keeps all three. */
  function createHistogramCanvas() {
    const wrap = document.createElement("div");
    wrap.id = "hist-section";
    const canvas = document.createElement("canvas");
    canvas.id = "hist-canvas";
    // Width/height attributes are the BACKING STORE, set by fitCanvas() to the
    // displayed size x dpr. These initial values only avoid a 300x150 default
    // flash on the very first frame.
    canvas.width = 380; canvas.height = 120;
    canvas.title = "Drag the dashed Min/Max handles, or type in the Min/Max "
                 + "inputs above, to set the mask range";
    const status = document.createElement("span");
    status.id = "hist-status";
    status.className = "msg";
    wrap.appendChild(canvas);
    wrap.appendChild(status);
    els.histCanvas = canvas;          // bound by reference; the node never changes
    return wrap;
  }

  function mountHistogramInCard() {
    if (!els.filterCards) return;
    const slot = els.filterCards.querySelector("#hist-slot");
    if (!slot) return;
    if (!els.histCanvas) createHistogramCanvas();
    // Moving an existing node is a no-op when it is already in place, so this
    // is safe to call on every render.
    if (els.histCanvas.parentElement !== slot) slot.appendChild(els.histCanvas);
  }

  function paramInput(f, p) {
    const v = f.params[p.key];
    // A param may carry its own human label and tooltip; fall back to the raw
    // key. "delta"/"threshold" are the schema's names, not the operator's , the
    // card says "Lag" and "Noise", and H3 exists to stop them being stripped
    // back to the bare keys.
    const lbl = p.label || p.key;
    const tip = p.title ? ` title="${p.title}"` : "";
    if (p.type === "bool")
      return `<label class="fparam"><input type="checkbox" data-f="${f.name}" data-p="${p.key}" ${v ? "checked" : ""}/> ${lbl}</label>`;
    if (p.type === "choice")
      return `<label class="fparam"${tip}>${lbl} <select data-f="${f.name}" data-p="${p.key}">` +
        p.options.map(o => `<option ${o === v ? "selected" : ""}>${o}</option>`).join("") + "</select></label>";
    // P20: the Threshold filter's value gets a slider beside the number. Dragging
    // a 0..255 threshold by typing is needlessly indirect, and it is the one
    // parameter an operator tunes by feel. Both controls stay in sync.
    if (f.name === "threshold" && p.key === "value")
      return `<label class="fparam fparam-slider">${p.key}
        <input type="range" class="fc-thresh-slider" data-f="${f.name}" data-p="${p.key}"
          min="${p.min}" max="${p.max}" step="${p.step}" value="${v}"
          aria-label="Threshold value"/>
        <input type="number" class="fc-thresh-num" data-f="${f.name}" data-p="${p.key}"
          min="${p.min}" max="${p.max}" step="${p.step}" value="${v}" style="width:64px"></label>`;
    return `<label class="fparam"${tip}>${lbl} <input type="number" data-f="${f.name}" data-p="${p.key}"
      min="${p.min}" max="${p.max}" step="${p.step}" value="${v}" style="width:70px"></label>`;
  }

  /* P13: Otsu as a recommendation on the Threshold filter. The server runs
     cv2.THRESH_OTSU per frame and reports the split it chose; this offers it as
     a one-click value instead of leaving the operator to read it off the
     histogram. It used to live on the tracker, where it re-ran Otsu per frame
     and offered a number for a DIFFERENT image (the view) than the one the
     tracker thresholds (the raw scene). */
  function thresholdOtsuRow() {
    const v = otsuValue;
    // No suggestion yet: say nothing. The mode selector right above it already
    // offers "Otsu", so an extra sentence telling the reader to pick it is
    // noise that only ever appears in the state where there is nothing to say.
    if (v == null) return "";
    return `<div class="fc-otsu"><span class="otsu-txt">Otsu suggests ${v}</span>
      <button type="button" class="btn btn-sm otsu-use" data-v="${v}">Use ${v}</button></div>`;
  }

  function renderFilters() {
    // Filter cards (enable + params). Each card carries its OWN gear, so it is
    // unambiguous which parameters the settings dialog is about; a single gear
    // for the whole pane made it look like one dialog covered every filter.
    // P20 adds two more per-card controls: a +/− collapse (its own dropdown,
    // sitting beside the gear , NOT a replacement for the section dropdowns)
    // and a Global/ROI scope switch.
    els.filterCards.innerHTML = filterDefs.map(f => `<div class="filter-card ${f.enabled ? "fc-on" : "fc-off"} ${f.collapsed ? "fc-collapsed" : ""} ${f.available === false ? "fc-unavailable" : ""}" data-name="${f.name}">
      <div class="fc-head"><label class="fc-head-main"><input type="checkbox" class="fc-enable" data-f="${f.name}" ${f.enabled ? "checked" : ""} ${f.available === false ? "disabled" : ""}/>
        <strong>${f.label}</strong><span class="fc-state">${f.available === false ? "n/a 12-bit" : (f.enabled ? "ON" : "OFF")}</span></label>
        <div class="fc-head-tools">
          <button type="button" class="fc-collapse" data-f="${f.name}"
            aria-expanded="${!f.collapsed}" aria-label="${f.collapsed ? "Expand" : "Collapse"} ${f.label}">${f.collapsed ? "+" : "−"}</button>
          <button type="button" class="btn-icon pane-gear filter-gear" data-filter="${f.name}"
            title="${f.label} settings" aria-label="${f.label} settings">
            <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><use href="#icon-gear"/></svg></button>
        </div></div>
      ${f.unavailable_reason ? `<p class="fc-na-reason">${f.unavailable_reason}</p>` : ""}
      <div class="fc-params" ${f.collapsed ? "hidden" : ""}>
        ${f.params_schema.map(p => paramInput(f, p)).join("")}
        ${scopeSwitch(f)}
      </div>
      ${f.name === "threshold" ? thresholdOtsuRow() : ""}
      ${f.name === "histogram_mask" ? '<div class="fc-plot" id="hist-slot"></div>' : ""}
    </div>`).join("");
    // P24: the histogram canvas is created ONCE and re-parented into the Histogram
    // Mask card after each render. Declaring it in the markup is not an option:
    // renderFilters() replaces the whole card list via innerHTML on every state
    // change, which would destroy a canvas element and its bitmap on each redraw.
    // Re-parenting keeps the same node (and its event listeners) alive.
    mountHistogramInCard();
    // Drag-drop order list. The right-hand span is the live per-filter cost,
    // right-aligned in the same row (see updateFilterTimings). It is written by
    // textContent only and never re-rendered: renderFilters() replaces this
    // list's innerHTML wholesale, so rebuilding it at 30 Hz would destroy any
    // drag in progress and make the row flicker. buildFilterOrderTimingSpans
    // creates the spans; updateFilterTimings only fills them in.
    els.filterOrderUl.innerHTML = filterDefs.map(f =>
      `<li class="dnd-item ${f.enabled ? "dnd-on" : "dnd-off"}" draggable="true" data-f="${f.name}">
        <span class="dnd-name">${f.label}</span><span class="dnd-ms" data-ms-for="${f.name}">n/a</span>
      </li>`).join("");
    bindDnD();
    // Per-filter gear. Stop propagation so it never lands on the card's own
    // click/change handler, which would re-apply the filter behind the dialog.
    els.filterCards.querySelectorAll(".filter-gear").forEach(btn =>
      btn.addEventListener("click", (e) => {
        e.preventDefault(); e.stopPropagation();
        window.PaneSettings.open("filter:" + btn.dataset.filter);
      }));
    // Param change handlers → live apply
    els.filterCards.querySelectorAll(".fc-enable").forEach(cb =>
      cb.addEventListener("change", () => applyFilter(cb.dataset.f)));
    // P20: slider and number must not fight. `input` fires continuously while
    // dragging, so the pair is synced live but the filter is only re-applied on
    // `change` (mouse-up) , one POST per drag instead of one per pixel.
    els.filterCards.querySelectorAll(".fc-thresh-slider, .fc-thresh-num").forEach(inp => {
      const card = inp.closest(".filter-card");
      // P24: apply WHILE dragging, not on release. The slider was only calling
      // applyFilter on `change`, which for a range input fires on mouse-up, so
      // the number tracked the drag but the view stayed frozen until you let
      // go , the operator tunes a threshold by watching the picture change, so
      // the picture has to move with the handle.
      //
      // Debounced, because a drag emits `input` per pixel: at 255 steps a
      // full-width sweep would be 255 POSTs. 45ms is below the point a human
      // reads as lag and above one request per animation frame.
      let liveTimer = null;
      inp.addEventListener("input", () => {
        const num = card.querySelector(".fc-thresh-num"), sl = card.querySelector(".fc-thresh-slider");
        if (inp === sl) num.value = sl.value; else sl.value = inp.value;
        clearTimeout(liveTimer);
        liveTimer = setTimeout(() => applyFilter(inp.dataset.f), 45);
      });
      // `change` still applies, so keyboard arrows and a typed value commit
      // immediately, and it flushes the debounce that `input` scheduled.
      inp.addEventListener("change", () => {
        clearTimeout(liveTimer);
        applyFilter(inp.dataset.f);
      });
    });
    els.filterCards.querySelectorAll("[data-p]:not(.fc-thresh-slider):not(.fc-thresh-num)")
      .forEach(inp => inp.addEventListener("change", () => applyFilter(inp.dataset.f)));
    // P20: the scope switch sends the same payload as any other param change, so
    // it needs no endpoint of its own , the server just reads one more key.
    els.filterCards.querySelectorAll(".fc-scope-box").forEach(cb =>
      cb.addEventListener("change", () => applyFilter(cb.dataset.f)));
    // P20: per-card collapse. State is local, not server-side: it is a view
    // preference, like the pane collapse, and persisting it in filters.json
    // would mean a re-render on every unrelated filter change.
    els.filterCards.querySelectorAll(".fc-collapse").forEach(btn =>
      btn.addEventListener("click", (e) => {
        e.preventDefault(); e.stopPropagation();
        const name = btn.dataset.f;
        const def = filterDefs.find(x => x.name === name);
        if (!def) return;
        def.collapsed = !def.collapsed;
        renderFilters();
      }));
    bindOtsuUse();
    syncHistogramControls();
  }

  async function applyFilter(name) {
    const card = els.filterCards.querySelector(`.filter-card[data-name="${name}"]`);
    const enabled = card.querySelector(".fc-enable").checked;
    const params = {};
    // Both threshold controls carry data-p, but they are the SAME parameter, so
    // collecting both would send a duplicate key. The number is authoritative
    // (the slider is kept in sync with it).
    card.querySelectorAll("[data-p]").forEach(inp => {
      if (inp.classList.contains("fc-thresh-slider")) return;
      params[inp.dataset.p] = inp.type === "checkbox" ? inp.checked :
        (inp.tagName === "SELECT" ? inp.value : +inp.value);
    });
    // P20: with no ROI the switch is disabled and MUST report "global", not the
    // stored value , otherwise clearing the ROI would leave a filter claiming to
    // be ROI-scoped while actually applying globally.
    const scope = currentRoi && card.querySelector(".fc-scope-box").checked ? "roi" : "global";
    try {
      const r = await api("POST", "/api/filters/set", { name, enabled, params, scope });
      reconcileFilterCard(r.filter);
      // Switching the Threshold filter into Otsu mode makes the server start
      // reporting a split, so pull it and repaint just that card's suggestion.
      if (name === "threshold") {
        const d = await api("GET", "/api/filters");
        otsuValue = d.otsu_value ?? null;
        const card2 = els.filterCards.querySelector('.filter-card[data-name="threshold"]');
        const row = card2 && card2.querySelector(".fc-otsu");
        // thresholdOtsuRow() returns "" when there is no suggestion, so the row
        // can be missing as well as stale. Replace-or-insert: patching
        // `row.outerHTML` alone left the suggestion invisible until a full
        // re-render, which is the one moment it is actually needed.
        const html = thresholdOtsuRow();
        if (html) {
          if (row) row.outerHTML = html;
          else if (card2) card2.insertAdjacentHTML("beforeend", html);
        } else if (row) {
          row.remove();
        }
        bindOtsuUse();
      }
    } catch (e) { toast(`Filter ${name}: ${e.message}`, "err"); }
  }

  // "Use N" writes the suggestion into the value box and applies it. The box is
  // the source of truth, so a full card re-render would be pointless churn.
  function bindOtsuUse() {
    els.filterCards.querySelectorAll(".otsu-use").forEach(btn =>
      btn.addEventListener("click", () => {
        const input = els.filterCards.querySelector(
          '.filter-card[data-name="threshold"] [data-p="value"]');
        if (!input) return;
        input.value = btn.dataset.v;
        applyFilter("threshold");
      }));
  }

  // Patch one card + its order entry in place. A full reload here would rebuild
  // the DOM under the user's cursor and drop focus mid-edit.
  function reconcileFilterCard(f) {
    if (!f || !f.name) return;
    const def = filterDefs.find(x => x.name === f.name);
    // P20: the server echoes scope back; keep it in step so a reload or a second
    // browser sees the same state. `collapsed` is deliberately NOT touched ,
    // it is local view state, not something the server owns.
    if (def) {
      def.enabled = f.enabled;
      if (f.scope) def.scope = f.scope;
      Object.assign(def.params, f.params || {});
    }
    const card = els.filterCards.querySelector(`.filter-card[data-name="${f.name}"]`);
    if (card) {
      card.classList.toggle("fc-on", !!f.enabled);
      card.classList.toggle("fc-off", !f.enabled);
      const badge = card.querySelector(".fc-state");
      if (badge) badge.textContent = f.enabled ? "ON" : "OFF";
    }
    const item = els.filterOrderUl.querySelector(`.dnd-item[data-f="${f.name}"]`);
    if (item) {
      item.classList.toggle("dnd-on", !!f.enabled);
      item.classList.toggle("dnd-off", !f.enabled);
    }
    syncHistogramControls();
  }

  // P24: the histogram plot and the Histogram Mask card edit the same filter, so
  // there is nothing left to mirror , the card is rendered straight from
  // `filterDefs` and the plot reads the card's live values (see histRange()).
  // A second set of Min/Max inputs used to sit under the plot, which meant two
  // controls for one filter and a silent way for them to disagree.
  function syncHistogramControls() { /* card is the single source; nothing to sync */ }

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
         </li>`).join("") || "<li class='pane-item'>none , click + Add</li>";
      els.trackersList.onclick = (event) => {
        const item = event.target.closest(".pane-item[data-name]");
        if (item) openTracker(item.dataset.name);
      };
      // The Run-script list first, with an explicit "None": a select with no
      // blank entry silently picks the first script for a tracker that has none.
      // Templates (scripts with variables) need values, so they are not offered.
      const sd = await api("GET", "/api/scripts");
      $("trk-script").innerHTML = `<option value="">None</option>` +
        sd.scripts.filter(s => !(s.vars || []).length).map(s => `<option>${s.name}</option>`).join("");
      // The editor panels are hidden until a tracker is selected, and the
      // array's Fit to walls button lives inside one of them. Without this the
      // button is unreachable and silently does nothing. Restore the previous
      // selection, or fall back to the first tracker.
      if (!selectedTracker && trackersCache.length) {
        openTracker(trackersCache[0].name);
      } else if (selectedTracker) {
        openTracker(selectedTracker);
      }
      lhsRefreshTrackers();
      depoRefreshTrackers();
      redrawCanvas();
    } catch (e) { console.warn(e); }
  }

  const TRK_WAVE = { amplitude: "trk-w-amplitude", offset: "trk-w-offset", period_ms: "trk-w-period",
    duty_pct: "trk-w-duty", noise: "trk-w-noise" };

  function openTrackerEditor(t) {
    els.trackerEmpty.style.display = "none";
    els.trackerEditor.style.display = "block";
    $("trk-name").value = t.name;
    $("trk-enabled").checked = t.enabled;
    const isArray = t.type === "array";
    // Arrays keep their "run" semantics, so the reset label has to say so.
    $("btn-tracker-reset").textContent = isArray ? "Reset array state" : "Reset edge state";
    const isWave = t.type === "square";
    $("trk-line-fields").hidden = isArray || isWave;
    $("trk-wave-fields").hidden = !isWave;
    if (isWave) for (const [k, id] of Object.entries(TRK_WAVE)) $(id).value = t.wave[k];
    $("trk-array-fields").hidden = !isArray;
    // Partial detection is an array mode: a line gate has no "both edges in
    // view" requirement to relax.
    $("trk-partial-wrap").hidden = !isArray;
    // Arrays redraw through the per-gate Redraw buttons, so the header button
    // is only meaningful for a single line gate.
    $("btn-tracker-edit-points").style.display = isArray || isWave ? "none" : "";
    $("btn-tracker-edit-points").textContent = "Edit Points";
    if (isArray) {
      // P13: 1 dp. The stored values are perspective-transformed floats with 17
      // significant digits, which is noise: a frame pixel is ~0.1 of these units
      // and the operator places gates by eye. The exact value stays in the
      // tracker; this is only the display.
      const px = (v) => (Math.round(v * 10) / 10);
      const fmt = g => g && g.point_a && g.point_b
        ? `(${px(g.point_a[0])}, ${px(g.point_a[1])}) → (${px(g.point_b[0])}, ${px(g.point_b[1])})`
        : "not set";
      $("trk-start-a").textContent = fmt(t.start_gate);
      $("trk-end-a").textContent = fmt(t.end_gate);
      const g = t.start_gate || {};
      // Fallback is half of the ACTIVE scale, not a literal 128, so a tracker
      // with no stored threshold opens at mid-grey at either depth.
      $("trk-thresh").value = g.threshold != null ? g.threshold : Math.round(fullScale / 2);
      $("trk-inv").checked = !!(t.inverted ?? g.inverted);
      $("trk-partial").checked = !!t.allow_partial;
      $("trk-depth").value = t.depth_um == null ? "" : t.depth_um;
    } else {
      const g = (t.gates && t.gates[0]) || {};
      $("trk-ax").value = (g.point_a || [0, 0])[0];
      $("trk-ay").value = (g.point_a || [0, 0])[1];
      $("trk-bx").value = (g.point_b || [0, 0])[0];
      $("trk-by").value = (g.point_b || [0, 0])[1];
      $("trk-thresh").value = g.threshold != null ? g.threshold : Math.round(fullScale / 2);
      $("trk-inv").checked = !!g.inverted;
    }
    // No action yet means no script and OFF. The script is always reset (it used
    // to carry over from the previously opened tracker).
    const a = (t.actions && t.actions[0]) || { edge: "rising", command: "", enabled: false };
    $("trk-edge").value = a.edge || "rising";
    $("trk-script").value = a.command || "";
    $("trk-act-enabled").checked = !!a.command && a.enabled === true;
    $("trk-act-enabled").disabled = !$("trk-script").value;
  }

  // The action's Enabled box means nothing without a script: clearing the
  // script turns it off, and choosing one leaves it off for the operator to arm.
  $("trk-script").addEventListener("change", () => {
    const none = !$("trk-script").value;
    $("trk-act-enabled").disabled = none;
    if (none) $("trk-act-enabled").checked = false;
  });

  // ── Add dropdown: Line gate | Array | Square wave ─────────────────────────
  // Anchored beside the Add button (the pane-header is the positioning
  // context), not pinned to a screen corner.
  const addMenu = $("tracker-add-menu"), addBtn = $("btn-tracker-add");
  let pendingArray = null;   // {name, start:{point_a,point_b}} between the two draws
  function closeAddMenu() {
    addMenu.hidden = true;
    addBtn.setAttribute("aria-expanded", "false");
  }
  addBtn.addEventListener("click", e => {
    e.stopPropagation();
    const open = addMenu.hidden;
    addMenu.hidden = !open;
    addBtn.setAttribute("aria-expanded", String(open));
  });
  addMenu.querySelectorAll("[data-new-tracker]").forEach(btn => {
    btn.addEventListener("click", () => {
      const kind = btn.dataset.newTracker;
      closeAddMenu();
      if (kind === "array") startArrayCreation();
      else if (kind === "square") createSquareTracker();
      else beginGateDraw(null);
    });
  });
  document.addEventListener("click", e => {
    if (!addMenu.hidden && !addMenu.contains(e.target) && e.target !== addBtn) closeAddMenu();
  });

  function nextTrackerName(prefix) {
    let i = trackersCache.length + 1;
    while (trackersCache.some(t => t.name === `${prefix}${i}`)) i++;
    return `${prefix}${i}`;
  }

  function startArrayCreation() {
    pendingArray = { name: nextTrackerName("Array"), start: null };
    if (!setInteractionState(ISTATE.GATE_DRAW)) return;
    canvas.style.cursor = "crosshair";
    toast("Array: draw the START gate , a line across the channel entrance");
  }

  async function createSquareTracker() {
    const mid = Math.round(fullScale / 2), name = nextTrackerName("Square");
    const t = { name, type: "square", enabled: true, actions: [], color: [0, 255, 0],
      wave: { amplitude: Math.round(fullScale * 0.4), offset: mid, period_ms: 1000, duty_pct: 50, noise: 0 },
      gates: [{ name: "Gate", threshold: mid, inverted: false, edge_trigger: "both" }] };
    try {
      await api("PUT", "/api/trackers", { trackers: [...trackersCache, t] });
      toast(`${name} created`, "ok");
      selectedTracker = name;
      await loadTrackers();
    } catch (e) { toast(`Tracker: ${e.message}`, "err"); }
  }

  function newGate(a, b) {
    return { name: "Gate", point_a: a, point_b: b,
             threshold: 128, inverted: false, edge_trigger: "both" };
  }

  // An array's channel is the four-sided shape its two gates make, exactly as
  // drawn; the server straightens that quad into a rectangle to read it. Nothing
  // re-detects the walls unless the operator presses Fit to walls.
  // `pending` is passed in rather than read from the module variable, because the
  // completion path calls exitDrawMode() first and that deliberately clears it.
  async function createArrayTracker(pending) {
    const p = pending || pendingArray;
    if (!p) return;
    const existing = p.existing;
    const t = {
      ...(existing || {}),
      name: p.name, type: "array",
      enabled: existing ? existing.enabled !== false : true,
      start_gate: { ...p.start, name: "Start" },
      end_gate: { ...p.end, name: "End" },
      actions: existing ? (existing.actions || []) : [],
      color: [0, 255, 0],
    };
    delete t.roi;                      // retired: older saved trackers carried one
    pendingArray = null;
    const list = existing
      ? trackersCache.map(x => (x.name === t.name ? t : x))
      : [...trackersCache, t];
    try {
      await api("PUT", "/api/trackers", { trackers: list });
      toast(`${t.name} ${existing ? "updated" : "created"}`, "ok");
      selectedTracker = t.name;
      await loadTrackers();
      openTracker(t.name);
    } catch (e) { toast(`Array tracker: ${e.message}`, "err"); }
  }

  const trackerWaveFromForm = () => Object.fromEntries(Object.entries(TRK_WAVE).map(([k, id]) => [k, +$(id).value]));

  function trackerFromForm() {
    const base = {
      name: $("trk-name").value.trim() || "Tracker",
      enabled: $("trk-enabled").checked,
      // No script chosen means no action at all, so nothing can fire.
      actions: $("trk-script").value
        ? [{ target: "script", command: $("trk-script").value,
             edge: $("trk-edge").value, enabled: $("trk-act-enabled").checked }]
        : [],
      color: [0, 255, 0],
    };
    const t = trackersCache.find(t => t.name === selectedTracker) || {};
    if (t.type === "array") {
      // An array keeps threshold/inverted at the TOP level; ChannelTracker
      // __post_init__ copies them onto both gates and overwrites anything sent
      // inside them. Writing them into the gates (as this used to) was silently
      // discarded, so moving the Threshold slider and pressing Save did nothing.
      return { ...base, type: "array",
        start_gate: t.start_gate, end_gate: t.end_gate,
        threshold: +$("trk-thresh").value, inverted: $("trk-inv").checked,
        allow_partial: $("trk-partial").checked,
        depth_um: +$("trk-depth").value > 0 ? +$("trk-depth").value : null,
        length_tolerance: t.length_tolerance };
    }
    return { ...base, type: t.type || "gate",
      ...(t.type === "square" ? { wave: trackerWaveFromForm() } : {}),
      gates: [{ ...(t.gates || [])[0], name: "Gate",
                point_a: [+$("trk-ax").value, +$("trk-ay").value],
                point_b: [+$("trk-bx").value, +$("trk-by").value],
                inverted: $("trk-inv").checked,
                threshold: +$("trk-thresh").value,
                edge_trigger: "both" }] };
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

  // Tracker settings apply live (Qt parity). Threshold persistence goes through
  // the shared rule so array trackers (tracker + both gates) stay in sync.
  for (const id of ["trk-inv", "trk-thresh", "trk-partial", "trk-depth", ...Object.values(TRK_WAVE)]) {
    $(id).addEventListener("change", async () => {
      if (!selectedTracker) return;
      const t = trackersCache.find(t => t.name === selectedTracker);
      if (!t) return;
      const gates = t.type === "array" ? [t.start_gate, t.end_gate] : t.gates || [];
      for (const g of gates) {
        if (!g) continue;
        g.inverted = $("trk-inv").checked;
      }
      // An array holds `inverted` at the TOP level and the server copies it
      // over both gates (ChannelTracker.__post_init__). Writing only the gates
      // meant the stale top-level false overwrote them on every PUT, so the
      // checkbox appeared to do nothing.
      if (t.type === "array") {
        t.inverted = $("trk-inv").checked;
        t.allow_partial = $("trk-partial").checked;
        t.depth_um = +$("trk-depth").value > 0 ? +$("trk-depth").value : null;
      }
      if (t.type === "square") t.wave = trackerWaveFromForm();
      if (!InteractionState.applyThreshold(t, $("trk-thresh").value)) return;
      t.enabled = $("trk-enabled").checked;
      try { await api("PUT", "/api/trackers", { trackers: trackersCache }); }
      catch (e) { toast(`Tracker update: ${e.message}`, "err"); }
    });
  }

  // Fit to walls is OPTIONAL and the only thing that detects the channel, for an
  // array and a line gate alike. The gates are whatever the operator drew; this
  // snaps them to the detected walls, and leaves them alone if none are found.
  async function fitToWalls() {
    const t = trackersCache.find(t => t.name === selectedTracker);
    if (!t) return toast("Select a tracker first", "err");
    const isArray = t.type === "array";
    if (!isArray && t.type !== "gate") return toast("Select a gate or array tracker first", "err");
    try {
      // snap=true: re-detect the channel AND rewrite the gate(s) to cross it
      // square, wall to wall. A hand-drawn gate is however long and at whatever
      // angle it was clicked, which makes the rectified strip pinch along its
      // length; snapping fixes the width for the whole run.
      const r = await api("POST",
        `/api/trackers/${encodeURIComponent(selectedTracker)}/recalibrate?snap=true`);
      if (r.snapped) {
        const mine = trackersCache.find(x => x.name === selectedTracker);
        if (isArray) {
          Object.assign(mine.start_gate, r.gates.start_gate);
          Object.assign(mine.end_gate, r.gates.end_gate);
        } else if (r.gate) {
          Object.assign(mine.gates[0], r.gate);
        }
        await api("PUT", "/api/trackers", { trackers: trackersCache });
        await loadTrackers();
        openTracker(selectedTracker);
        toast(isArray ? "Start and end gates fitted to the channel walls"
                      : "Gate fitted to the channel walls", "ok");
      } else {
        toast(isArray ? "No channel found , the start and end gates were left exactly as drawn"
                      : "No channel found , the gate was left exactly as drawn", "err");
      }
    } catch (e) { toast(`Fit: ${e.message}`, "err"); }
  }
  $("btn-trk-recalibrate").addEventListener("click", async () => { await fitToWalls(); refreshWallDebug(); });
  try { $("trk-show-walls").checked = localStorage.getItem("maldi.showWalls") === "1"; } catch (e) { /* default off */ }
  $("trk-show-walls").addEventListener("change", () => {
    try { localStorage.setItem("maldi.showWalls", wallsShown() ? "1" : "0"); } catch (e) { /* per-viewer convenience */ }
    setTimeout(syncWallDebugTimer, 0);        // after the rest of init has declared the canvas
  });
  syncWallDebugTimer();
  $("btn-trk-fit-gate").addEventListener("click", fitToWalls);

  // P13: the "Auto" (Otsu) button is gone from the tracker , Otsu is a filter
  // now (Filters ▸ Threshold), not a per-tracker action.

  $("btn-tracker-delete").addEventListener("click", async () => {
    if (!selectedTracker) return;
    const name = selectedTracker;
    const ok = await askConfirm({
      title: "Delete tracker?",
      body: `"${name}" will be removed, along with its gate geometry and edge actions. This cannot be undone.`,
      okLabel: "Delete tracker",
    });
    if (!ok) return;
    const others = trackersCache.filter(t => t.name !== name);
    try {
      await api("PUT", "/api/trackers", { trackers: others });
      selectedTracker = null;
      els.trackerEditor.style.display = "none";
      els.trackerEmpty.style.display = "block";
      await loadTrackers();
      toast(`Deleted ${name}`, "ok");
    } catch (e) { toast(`Delete ${name}: ${e.message}`, "err"); }
  });

  $("btn-tracker-reset").addEventListener("click", async () => {
    if (selectedTracker) await api("POST", `/api/trackers/${encodeURIComponent(selectedTracker)}/reset`);
  });

  function openTracker(name) {
    // Activating the mini-pane re-enters loadTrackers(), which restores the
    // selection by calling back into here. The tab is already active by then, so
    // this only recurses once, but the guard keeps it to exactly one pass.
    if (openingTracker) return;
    openingTracker = true;
    try {
      openTrackerInner(name);
    } finally {
      openingTracker = false;
    }
  }

  function openTrackerInner(name) {
    const trackerTab = document.querySelector('.mini-tab[data-pane="trackers"]');
    if (trackerTab && !trackerTab.classList.contains("active")) trackerTab.click();
    selectedTracker = name;
    els.trackersList.querySelectorAll(".pane-item").forEach(x =>
      x.classList.toggle("selected", x.dataset.name === name));
    const t = trackersCache.find(t => t.name === name);
    if (t) openTrackerEditor(t);
  }

  async function renderTrackerPlot() {
    if (!trackerTelemetry || !selectedTracker) return;
    const t = trackerTelemetry.find(item => item.name === selectedTracker);
    if (!t) return;
    const selected = trackersCache.find(item => item.name === selectedTracker);
    const isArray = t.type === "array";
    // Arrays plot space, not time: x is position along the channel, so the
    // trace is a "wave" that moves as droplets pass. The view-window slider is
    // a time control and has no meaning here.
    const windowInput = $("trk-window");
    if (windowInput) windowInput.closest(".tracker-plot-controls").style.display = isArray ? "none" : "";
    const allHistory = t.history || [], allEdges = t.edges || [];
    const sampleCount = Math.max(1, Math.min(allHistory.length, Math.round((sourceFps || 30) * plotWindowSeconds)));
    const h = allHistory.slice(-sampleCount), edges = allEdges.slice(-sampleCount);
      const { W, H, ctx } = fitCanvas(els.trkHistory);
      ctx.clearRect(0, 0, W, H);
      // y-axis ticks + gridlines. BOTH kinds of plot are 0..255 grey: an array
      // detector thresholds raw grey (`gray > threshold`), so its profile is
      // mean grey, and a line gate plots grey. The array used to plot a 0..1
      // liquid fraction here, which no 0..255 threshold could be drawn against.
      ctx.strokeStyle = "#333"; ctx.fillStyle = "#777"; ctx.font = "10px monospace";
      // Axis ticks at 0 / half / full of the ACTIVE scale, so the labels read
      // 0 / 128 / 255 at 8-bit and 0 / 2048 / 4095 at 12-bit.
      const axisMax = fullScale;
      const axisTicks = [0, Math.round(fullScale / 2), fullScale];
      const axisLabel = (v) => String(v);
      // P13: the labels sit in a 26px gutter on the left so they cannot collide
      // with the trace or the "start" marker, which both begin at x=0.
      const GUT = 26;
      axisTicks.forEach(v => {
        const y = H - (v / axisMax) * H;
        ctx.beginPath(); ctx.moveTo(GUT, y); ctx.lineTo(W, y); ctx.stroke();
        ctx.fillText(axisLabel(v), 2, Math.max(9, y - 2));
      });

      if (isArray) return renderArraySpatial(ctx, W, H, t, selected, GUT);

      if (!h.length) return;
      // Same gutter as the axis labels, so the trace starts clear of them.
      const plotW = Math.max(1, W - GUT);
      const xAt = (i) => GUT + (i / Math.max(h.length - 1, 1)) * plotW;
      ctx.strokeStyle = "#4af"; ctx.lineWidth = 1.5; ctx.beginPath();
      h.forEach((v, i) => {
        // fullScale, not a literal 255: at 12-bit the intensity history is
        // 0..4095 and a hardcoded 255 would draw the whole trace flat on the
        // floor of the plot.
        const y = H - (Math.min(fullScale, Math.max(0, v)) / fullScale) * H;
        i === 0 ? ctx.moveTo(xAt(i), y) : ctx.lineTo(xAt(i), y);
      });
      ctx.stroke(); ctx.lineWidth = 1;
      // P24: which edges FIRED, not which edge the action is configured for.
      // The old test compared the marker against the <select> value, so a dot
      // went green because the operator had picked "rising" in a dropdown --
      // not because a droplet was detected. That is why the indicator updated
      // about half the time: it was showing configuration, and `ev` is only
      // ever "rising"/"falling" when there IS a detection on the plot.
      const fired = new Set((h.edges || edges || []).filter(Boolean));
      const selectedEdge = fired.size ? [...fired] : [];
      // draggable threshold line (live value of the form input)
      const th = +$("trk-thresh").value || 128;
      const ty = InteractionState.yForThreshold(th, H, fullScale);
      ctx.strokeStyle = "#c33"; ctx.setLineDash([4, 4]);
      ctx.beginPath(); ctx.moveTo(GUT, ty); ctx.lineTo(W, ty);
      ctx.stroke(); ctx.setLineDash([]);
      // An edge is the trace crossing the threshold, so the marker is pinned to
      // that intersection (y = threshold) rather than to the post-edge peak.
      edges.forEach((ev, i) => {
        if (!ev) return;
        const crossing = InteractionState.crossingX(h, i, th);
        const x = GUT + ((crossing == null ? i : crossing) / Math.max(h.length - 1, 1)) * plotW;
        const selectedDot = fired.has(ev);
        ctx.fillStyle = selectedDot ? "#20e020" : "#777";
        ctx.strokeStyle = selectedDot ? "#eaffea" : "#333";
        ctx.lineWidth = selectedDot ? 1 : 0.5;
        ctx.beginPath(); ctx.arc(x, ty, selectedDot ? 5 : 3.5, 0, Math.PI * 2);
        ctx.fill(); if (selectedDot) ctx.stroke();
      });
      const lastRawEdge = [...edges].reverse().find(Boolean) || "none";
      // P13: the selected edge is already shown by the <select> above and the
      // last edge is implied by the flashing marker, so only the live value and
      // the count earn their place here.
      $("trk-measurements").textContent = `${Number(h[h.length - 1] || 0).toFixed(1)} · last ${lastRawEdge}`;
      $("trk-edge-counters").textContent = `Detections ${t.count ?? 0}`;
  }

  // The array run counters, shared by the plotted and no-profile paths so the
  // two can never drift apart. A table, built once: the unit dropdowns live in
  // it, so rewriting it every frame would close them under the cursor.
  //
  // Each measurement is held in one base unit and scaled for display: volume in
  // nL, speed in um/s, flow in nL/min.
  const ARRAY_UNITS = {
    volume: { opts: [["nL", 1], ["pL", 1000]], pref: "nL" },
    speed:  { opts: [["µm/s", 1], ["mm/s", 1e-3]], pref: "µm/s" },
    flow:   { opts: [["nL/min", 1], ["pL/min", 1000]], pref: "nL/min" },
  };
  try {
    const saved = JSON.parse(localStorage.getItem("maldi.arrayUnits") || "{}");
    for (const [k, u] of Object.entries(ARRAY_UNITS))
      if (u.opts.some(o => o[0] === saved[k])) u.pref = saved[k];
  } catch (e) { /* storage unavailable: the defaults stand */ }
  let lastArrayTracker = null;

  // Fixed significant-figure-ish formatting, so a value never jumps between
  // "0.123" and "123456" widths as the unit changes.
  function fmtReadout(v) {
    const a = Math.abs(v);
    return v.toFixed(a >= 100 ? 0 : a >= 10 ? 1 : a >= 1 ? 2 : 3);
  }

  function arrayTable() {
    const box = $("trk-edge-counters");
    if (box.firstElementChild && box.firstElementChild.id === "trk-array-table") return box.firstElementChild;
    const unitCell = key => `<select class="unit-select" data-unit="${key}" aria-label="${key} unit">` +
      ARRAY_UNITS[key].opts.map(o => `<option${o[0] === ARRAY_UNITS[key].pref ? " selected" : ""}>${o[0]}</option>`).join("") +
      `</select>`;
    box.innerHTML = `<table id="trk-array-table" class="readout-table"><tbody>
      <tr><th scope="row">Droplets</th><td data-cell="count"></td><td></td></tr>
      <tr><th scope="row">Size</th><td data-cell="size"></td><td data-cell="size-unit"></td></tr>
      <tr><th scope="row">Volume</th><td data-cell="volume"></td><td>${unitCell("volume")}</td></tr>
      <tr><th scope="row">Speed</th><td data-cell="speed"></td><td data-cell="speed-unit">${unitCell("speed")}</td></tr>
      <tr><th scope="row">Flow rate</th><td data-cell="flow"></td><td>${unitCell("flow")}</td></tr>
      <tr data-row="discarded" hidden><th scope="row">Discarded</th><td data-cell="discarded"></td><td></td></tr>
      </tbody></table>`;
    box.firstElementChild.addEventListener("change", ev => {
      const key = ev.target.dataset && ev.target.dataset.unit;
      if (!key) return;
      ARRAY_UNITS[key].pref = ev.target.value;
      try {
        localStorage.setItem("maldi.arrayUnits", JSON.stringify(
          Object.fromEntries(Object.entries(ARRAY_UNITS).map(([k, u]) => [k, u.pref]))));
      } catch (e) { /* per-viewer convenience only */ }
      if (lastArrayTracker) arrayCounters(lastArrayTracker);
    });
    return box.firstElementChild;
  }

  function arrayCounters(t) {
    lastArrayTracker = t;
    const table = arrayTable();
    const cell = name => table.querySelector(`[data-cell="${name}"]`);
    // In um and um/s once the objective is calibrated; otherwise the raw px the
    // tracker measures in, and nothing derived from a calibration.
    const k = t.um_per_px > 0 ? t.um_per_px : null;
    const factor = key => ARRAY_UNITS[key].opts.find(o => o[0] === ARRAY_UNITS[key].pref)[1];
    const missing = (el, why) => { el.textContent = "—"; el.title = why; };
    const show = (el, v) => { el.textContent = fmtReadout(v); el.title = ""; };

    cell("count").textContent = String(t.count ?? 0);
    const size = Number(t.width_px || 0) * (k || 1);
    show(cell("size"), size);
    cell("size-unit").textContent = k ? "µm" : "px";
    const speed = Number(t.speed_px_s || 0) * (k || 1);
    // Uncalibrated, speed has one unit (px/s); the dropdown only exists once
    // there is a um/s to rescale.
    const speedSel = table.querySelector('[data-unit="speed"]');
    speedSel.hidden = !k;
    show(cell("speed"), k ? speed * factor("speed") : speed);
    let pxLabel = table.querySelector("[data-px-unit]");
    if (!pxLabel) {
      pxLabel = document.createElement("span"); pxLabel.dataset.pxUnit = "1"; pxLabel.textContent = "px/s";
      speedSel.after(pxLabel);
    }
    pxLabel.hidden = !!k;

    const need = (what) => k ? `Set the channel depth to get the ${what}` : "Choose a calibrated Magnification first";
    if (t.volume_nl != null) show(cell("volume"), t.volume_nl * factor("volume"));
    else missing(cell("volume"), need("droplet volume"));
    if (t.flow_rate_nl_min != null) show(cell("flow"), t.flow_rate_nl_min * factor("flow"));
    else missing(cell("flow"), need("flow rate") + (k ? " (and wait for a droplet to pass)" : ""));

    const partial = table.querySelector('[data-row="discarded"]');
    partial.hidden = !t.allow_partial;
    if (t.allow_partial) cell("discarded").textContent = String(t.partial_discards ?? 0);
  }

  // Array spatial plot: x = position along the channel (0 = start gate,
  // 1 = end gate), y = mean intensity. A passing droplet shows as a bump that
  // travels left-to-right, which is the "wave" the array type is for.
  function renderArraySpatial(ctx, W, H, t, selected, GUT) {
    // Mean GREY per column on the ACTIVE scale (0..255 at 8-bit, 0..4095 at
    // 12-bit) , the signal the threshold actually cuts.
    const profile = t.raw_profile || t.profile || [];
    // The threshold line is read from the input on EVERY frame, so dragging it
    // moves the line under the cursor. It used to be a hardcoded H/2 that no
    // edit could touch: the number moved, the plot did not.
    const thVal = Math.max(0, Math.min(fullScale, +$("trk-thresh").value || 0));
    const th = H - (thVal / fullScale) * H;
    if (!profile.length) {
      // The threshold line is drawn BEFORE this early return on purpose. A
      // threshold above the channel's grey range makes the channel vanish, and
      // the old code returned first , so the handle vanished with it and the
      // drag looked dead exactly when it mattered most.
      ctx.strokeStyle = "#c33"; ctx.setLineDash([4, 4]);
      ctx.beginPath(); ctx.moveTo(GUT, th); ctx.lineTo(W, th); ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = "#c33"; ctx.font = "9px monospace";
      ctx.fillText(`th ${Math.round(thVal)}`, GUT + 4, Math.max(9, th - 3));
      $("trk-measurements").textContent = "No profile , check the gates span the channel";
      // The counter still applies: droplets counted before the channel was lost
      // are still droplets counted. Blanking it hid the run total exactly when
      // something had gone wrong and the operator most wants to see it.
      arrayCounters(t);
      return;
    }
    // start/end gate markers. The x mapping is offset by the axis gutter so the
    // plot area and the label area do not overlap: position 0 sits at the gutter
    // edge, not at the very left of the canvas.
    const plotW = Math.max(1, W - GUT);
    const xAt = (i) => GUT + (i / Math.max(profile.length - 1, 1)) * plotW;
    ctx.strokeStyle = "#2a6"; ctx.lineWidth = 1; ctx.font = "9px monospace";
    ctx.beginPath(); ctx.moveTo(GUT, H); ctx.lineTo(GUT, 0); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(W, H); ctx.lineTo(W, 0); ctx.stroke();
    ctx.fillStyle = "#2a6"; ctx.fillText("start", GUT + 3, 10); ctx.fillText("end", W - 22, 10);

    // the trace, on the active grey scale (0..255 at 8-bit, 0..4095 at 12-bit)
    ctx.strokeStyle = "#4af"; ctx.lineWidth = 1.5; ctx.beginPath();
    profile.forEach((v, i) => {
      const y = H - (Math.min(fullScale, Math.max(0, v)) / fullScale) * H;
      i ? ctx.lineTo(xAt(i), y) : ctx.moveTo(xAt(i), y);
    });
    ctx.stroke(); ctx.lineWidth = 1;

    // Threshold: fill the region that counts as "oil" so the bump is obvious.
    // Canvas y grows DOWNWARD and `th` is measured from the top (the plot maps
    // 255 -> y=0), so the two modes shade OPPOSITE halves:
    //   normal   (active = grey >  threshold) -> the region ABOVE the line
    //   inverted (active = grey <  threshold) -> the region BELOW it
    // This was one unconditional fillRect that only swapped the colour, so the
    // normal case highlighted the half that does NOT trigger. The shaded half
    // has to follow `inverted` in geometry, not only in hue.
    const inverted = !!(selected?.inverted ?? selected?.start_gate?.inverted);
    ctx.fillStyle = inverted ? "rgba(80,140,255,.16)" : "rgba(255,190,80,.16)";
    ctx.fillRect(GUT, inverted ? th : 0, plotW, inverted ? H - th : th);
    ctx.strokeStyle = "#c33"; ctx.setLineDash([4, 4]);
    ctx.beginPath(); ctx.moveTo(GUT, th); ctx.lineTo(W, th); ctx.stroke(); ctx.setLineDash([]);
    // Label the line so the drag has a visible handle, not just a hairline.
    ctx.setLineDash([]);
    ctx.fillStyle = "#c33"; ctx.font = "9px monospace";
    ctx.fillText(`th ${Math.round(thVal)}`, GUT + 4, Math.max(9, th - 3));

    // P25: a green dot on each threshold crossing. The detector IS these two
    // crossings -- the pair is the droplet and the gap between them is its size
    // -- so this is the one place on screen where "what counted" and "what is
    // drawn" are the same object. Green because this is a detection; red is
    // already the gate lines on the canvas. Drawn on the trace at the threshold
    // line, which is exactly where the server found the crossing.
    //
    // Colour follows the Edge Action: the crossing the action fires on is
    // green and the opposite one red ("both" makes every dot green). `rise` is
    // the droplet's trailing edge -- the gate going active again, i.e. a
    // "rising" edge -- and `fall` its leading edge, in either polarity.
    const edgeSel = $("trk-edge").value;
    for (const e of (t.droplet_edges || [])) {
      if (!e || e.frac == null) continue;   // a frame with no profile reports none
      const x = xAt(e.frac * Math.max(0, profile.length - 1));
      const y = H - (Math.min(fullScale, Math.max(0, +e.y || 0)) / fullScale) * H;
      const hit = edgeSel === "both"
        || (e.kind === "rise" && edgeSel === "rising")
        || (e.kind === "fall" && edgeSel === "falling");
      ctx.fillStyle = hit ? "#20e020" : "#e03030";
      ctx.beginPath(); ctx.arc(x, y, 3.5, 0, Math.PI * 2); ctx.fill();
    }

    // P13: the units are on the y-axis and the threshold is labelled on the
    // line itself, so repeating both here was pure noise.
    $("trk-measurements").textContent = `${profile.length} columns`;
    // P7B: the #trk-thresh-hint line is gone, and nothing replaces it. It was
    // filled only when the channel was a flat grey and set to "" otherwise, so
    // it appeared and vanished with the 30 Hz profile tick and the panel visibly
    // flinched. The panel keeps only the fields the operator acts on.
    arrayCounters(t);
  }

  let plotWindowSeconds = 1;

  function trackerIsFlashing(t) {
    // P24: this used to also require the action's CONFIGURED edge to match the
    // pulse's edge. That made the indicator show configuration, not detection:
    // a rising detection on a tracker whose action was set to "falling"
    // produced no green at all, which is why it appeared to update only about
    // half the time. A droplet crossed the gate, so the gate goes green --
    // what the action is configured to listen for is a separate question, and
    // conflating them hid a real crossing from the operator.
    const pulse = trackerPulses.get(t.name);
    if (!pulse || pulse.edge !== t.last_edge) return false;
    return performance.now() - pulse.started < TRACKER_FLASH_MS;
  }

  // P24: per-GATE flash for array trackers. The start and end gates are
  // separate crossings, so they light independently: a droplet at the start
  // gate must not paint the end gate green too. Returns true only for the gate
  // the pulse actually fired on.
  function gateIsFlashing(t, tag) {
    if (t.type !== "array") return trackerIsFlashing(t);
    const pulse = trackerPulses.get(t.name);
    if (!pulse || pulse.edge !== t.last_edge) return false;
    if (performance.now() - pulse.started >= TRACKER_FLASH_MS) return false;
    return !pulse.gate || pulse.gate === tag;
  }

  function renderTrackerColors() {
    els.trackersList.querySelectorAll(".pane-item[data-name]").forEach(li => {
      const t = trackersCache.find(item => item.name === li.dataset.name);
      const dot = li.querySelector("span");
      if (!t || !dot) return;
      // P24: detection-driven, same as the canvas. The action's configured edge
      // is no longer consulted here -- a real crossing lights the dot.
      dot.style.color = trackerIsFlashing(t) ? "#0f0" : "#f33";
    });
  }

  const InteractionState = window.InteractionState;
  const ISTATE = InteractionState.STATES;
  const MIN_GATE_LENGTH_PX = 8;
  /* A stray click-drag of a few pixels must not silently overwrite a good ROI.
     16 frame px is still a tiny ROI, so this costs nothing in practice. */
  const MIN_ROI_FRAME_PX = 16;

  function bindThresholdDrag() {
    const dragFromEvent = e => {
      const r = els.trkHistory.getBoundingClientRect();
      // cssSize, not el.height: the backing store is dpr-scaled, and the
      // plot's y<->value mapping is defined in CSS pixels.
      const { H } = cssSize(els.trkHistory);
      const y = (e.clientY - r.top) * H / r.height;
      // fullScale, so dragging on a 12-bit plot yields a 0..4095 value rather
      // than a 0..255 one , the drag is the primary way a threshold is set, and
      // a hardcoded 255 here would silently clamp every 12-bit threshold down.
      $("trk-thresh").value = InteractionState.thresholdFromY(y, H, fullScale);
      renderTrackerPlot();
    };
    els.trkHistory.addEventListener("pointerdown", e => {
      if (!selectedTracker || !setInteractionState(ISTATE.THRESHOLD_DRAG)) return;
      els.trkHistory.setPointerCapture(e.pointerId);
      dragFromEvent(e);
    });
    els.trkHistory.addEventListener("pointermove", e => {
      if (drawMode !== ISTATE.THRESHOLD_DRAG) return;
      dragFromEvent(e);
    });
    const finish = async () => {
      if (drawMode !== ISTATE.THRESHOLD_DRAG) return;
      setInteractionState(null);
      const t = trackersCache.find(item => item.name === selectedTracker);
      if (!t || !InteractionState.applyThreshold(t, $("trk-thresh").value)) return;
      try { await api("PUT", "/api/trackers", { trackers: trackersCache }); }
      catch (e) { toast(`Threshold: ${e.message}`, "err"); }
    };
    els.trkHistory.addEventListener("pointerup", finish);
    els.trkHistory.addEventListener("pointercancel", finish);
  }

  bindThresholdDrag();
  const windowInput = $("trk-window");
  windowInput?.addEventListener("input", () => {
    plotWindowSeconds = +windowInput.value;
    $("trk-window-value").textContent = `${plotWindowSeconds.toFixed(1)} s`;
    renderTrackerPlot();
  });
  // The array plot colours its crossing dots by the selected edge, so a change
  // must repaint at once rather than wait for the next telemetry tick (which
  // never comes on a paused stream).
  $("trk-edge")?.addEventListener("change", () => renderTrackerPlot());

  // ── stream draw layer: tracker gates + histogram ROI ─────
  // drawMode is the single interaction state (null = idle). Transitions are
  // validated so a draw cannot silently become a pan or a drag.
  let drawMode = null, gatePts = [], roiDrag = null;
  // Ruler: finished lines persist (right-click one to delete). Points are in
  // FRAME pixels, so lines stay put under zoom/pan. measurePending = first click.
  let measurements = [], measurePending = null;
  // Ctrl is a MODIFIER here, never a keypress action: keydown auto-repeat would
  // otherwise flip the override on and off while the operator holds it.
  let panOverrideHeld = false;
  window.addEventListener("keydown", e => { if (e.key === "Control") panOverrideHeld = true; }, true);
  window.addEventListener("keyup", e => { if (e.key === "Control") panOverrideHeld = false; }, true);
  // Losing focus with Ctrl held would otherwise strand the override on.
  window.addEventListener("blur", () => { panOverrideHeld = false; });
  let gateEditName = null, lastMouse = [0, 0], histRoi = null;
  function setInteractionState(next) {
    if (!InteractionState.canTransition(drawMode, next)) return false;
    drawMode = next;
    if (!InteractionState.isDrawing(next)) { gatePts = []; roiDrag = null; }
    return true;
  }
  // true full-resolution frame dims (state WS); the JPEG stream is downscaled,
  // so all gate/ROI coordinates must map to full-res frame pixels.
  const frameDims = { w: 0, h: 0 };
  const canvas = els.drawCanvas;

  // Re-open /stream.mjpeg. Only after the first open (deferred to window load,
  // see below); the query string makes it a new request, not a cached one.
  function reattachStream() {
    const img = $("stream");
    if (!img.getAttribute("src")) return;
    img.src = `/stream.mjpeg?t=${Date.now()}`;
  }

  function streamDims() {
    const img = $("stream");
    return { w: frameDims.w || img.naturalWidth || 1,
             h: frameDims.h || img.naturalHeight || 1 };
  }
  // The JPEG is downscaled (to fit 960x600), so its natural size is NOT the
  // frame's. streamDims() falls back to it only so the canvas has something to
  // divide by; a click must never be converted with it, or the ROI or gate is
  // stored at ~half its true position and every filter lands up-left of where
  // it was drawn.
  function frameKnown() { return frameDims.w > 0 && frameDims.h > 0; }
  async function ensureFrameDims() {
    if (frameKnown()) return true;
    try {
      const st = await api("GET", "/api/state");
      if (st.frame_w && st.frame_h) { frameDims.w = st.frame_w; frameDims.h = st.frame_h; }
    } catch (e) { /* no answer: the caller refuses the click */ }
    return frameKnown();
  }

  // P12: publish how much vertical space is NOT the stream, so the CSS cap on
  // #stream-container can be `calc(100vh - <that>)`. Measured rather than
  // hard-coded, because the header, tab strip, stream bar and status row all
  // change height with the content and a magic number drifts out of date.
  function syncAppChrome() {
    const stream = $("stream-container");
    if (!stream) return;
    const rect = stream.getBoundingClientRect();
    // Everything from the top of the document down to the top of the stream…
    let above = rect.top + window.scrollY;
    // …plus everything after the stream inside its own column (the FPS bar and
    // the key hints). Measuring only body-level children misses these, which is
    // what left the camera clipping the bottom of a short window.
    for (let node = stream.nextElementSibling; node; node = node.nextElementSibling) {
      above += node.getBoundingClientRect().height;
    }
    const chrome = Math.max(60, above + 8);
    document.documentElement.style.setProperty("--app-chrome", `${Math.ceil(chrome)}px`);
  }

  function syncCanvasSize() {
    syncAppChrome();
    const container = $("stream-container");
    const rect = container.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const img = $("stream");
    img.style.width = `${rect.width}px`;
    img.style.height = `${rect.height}px`;
    // The gate/contour overlay is drawn in CSS pixels; fitCanvas only supplies
    // the dpr-scaled backing store and pre-scales the context. Consumers below
    // read the CSS size via cssSize(), never el.width/el.height.
    fitCanvas(canvas);
    applyZoomTransform();
  }
  window.addEventListener("resize", syncCanvasSize);

  /* P13: draggable splitter between the camera and the tab column.
     --cam-col is a plain pixel width, clamped so neither column can be dragged
     out of existence. The clamp is what keeps the tabs usable: without a floor
     on the right column, dragging right far enough would collapse it to nothing
     with no way to get it back except the stored value. */
  const CAM_MIN = 320;          // below this the gate overlay is unusable
  const RIGHT_MIN = 380;        // matches the clamp() floor on the right track
  const CAM_COL_KEY = "maldi.camCol";

  function camColLimits() {
    const layout = $("control-layout");
    const gap = 8, splitter = 14;
    const total = layout.getBoundingClientRect().width;
    // The width the right column leaves us, AND the width the camera's own
    // aspect ratio allows.
    //
    // #stream-container carries `max-height: calc(100vh - --app-chrome)` so a
    // short window cannot push the camera past the bottom of the viewport. But
    // max-height caps the HEIGHT only: past that point the width kept growing
    // while the height was pinned, and since #stream is `object-fit: fill` the
    // image stretched. Measured on a 2000x1000 window with --app-chrome 125px
    // and a 1.592 stream: at 1600px the camera was 1600x875, an aspect ratio of
    // 1.829 against a native 1.600. The fix is to refuse widths the height
    // budget cannot honour, so the aspect ratio holds at every legal width.
    const chrome = parseFloat(getComputedStyle(document.documentElement)
      .getPropertyValue("--app-chrome")) || 0;
    const ar = parseFloat(getComputedStyle(document.documentElement)
      .getPropertyValue("--stream-ar")) || 1.6;
    const heightBudget = Math.max(120, window.innerHeight - chrome);
    const byAspect = Math.floor(heightBudget * ar);
    const byLayout = Math.floor(total - RIGHT_MIN - gap * 2 - splitter);
    return { min: CAM_MIN, max: Math.max(CAM_MIN, Math.min(byAspect, byLayout)) };
  }
  function setCamCol(px, persist) {
    // P24: below 900px the layout stacks and the splitter is display:none, so
    // there is no column to size. Writing --cam-col anyway would leave a stale
    // pixel width on :root that silently overrides the stacked single-column
    // rule the moment the window is widened again.
    const splitter = $("cam-splitter");
    if (splitter && !splitter.offsetParent) return null;
    const { min, max } = camColLimits();
    const v = Math.round(Math.max(min, Math.min(max, px)));
    document.documentElement.style.setProperty("--cam-col", `${v}px`);
    if (persist) { try { localStorage.setItem(CAM_COL_KEY, String(v)); } catch (e) {} }
    // The camera element, the overlay canvas and the app-chrome height all
    // follow from the column width, so re-measure on every step of the drag.
    syncCanvasSize();
    return v;
  }
  function bindCamSplitter() {
    const el = $("cam-splitter");
    if (!el) return;
    // Restore before the first paint of the stream so the camera does not jump.
    try {
      const saved = parseInt(localStorage.getItem(CAM_COL_KEY) || "", 10);
      if (Number.isFinite(saved)) setCamCol(saved, false);
    } catch (e) { /* storage disabled: keep the default layout */ }

    let dragging = false;
    const move = (e) => {
      if (!dragging) return;
      e.preventDefault();
      setCamCol(e.clientX - $("control-layout").getBoundingClientRect().left, false);
    };
    el.addEventListener("pointerdown", (e) => {
      dragging = true;
      el.classList.add("dragging");
      el.setPointerCapture(e.pointerId);   // capture: the drag survives leaving the bar
      e.preventDefault();
    });
    el.addEventListener("pointermove", move);
    const stop = (e) => {
      if (!dragging) return;
      dragging = false;
      el.classList.remove("dragging");
      try { el.releasePointerCapture(e.pointerId); } catch (err) {}
      setCamCol(parseFloat(getComputedStyle(document.documentElement)
        .getPropertyValue("--cam-col")), true);   // persist the clamped value
    };
    el.addEventListener("pointerup", stop);
    el.addEventListener("pointercancel", stop);
    // Keyboard: a separator is focusable and must be operable without a mouse.
    el.addEventListener("keydown", (e) => {
      const cur = parseFloat(getComputedStyle(document.documentElement)
        .getPropertyValue("--cam-col")) || $("stream-container").getBoundingClientRect().width;
      const step = e.shiftKey ? 64 : 16;
      if (e.key === "ArrowLeft") { setCamCol(cur - step, true); e.preventDefault(); }
      else if (e.key === "ArrowRight") { setCamCol(cur + step, true); e.preventDefault(); }
      else if (e.key === "Home") { setCamCol(camColLimits().min, true); e.preventDefault(); }
      else if (e.key === "End") { setCamCol(camColLimits().max, true); e.preventDefault(); }
    });
    // A window narrower than the two minimums makes the stored width invalid;
    // re-clamp rather than letting the grid overflow.
    window.addEventListener("resize", () => {
      if (document.documentElement.style.getPropertyValue("--cam-col"))
        setCamCol(parseFloat(getComputedStyle(document.documentElement)
          .getPropertyValue("--cam-col")), false);
    });
  }
  bindCamSplitter();

  // The canvas is a fixed viewport overlay; only the image is transformed.
  // Convert a viewport coordinate into the untransformed image coordinate.
  const geometry = window.ViewportGeometry;
  function viewportToImage(x, y) {
    const p = geometry.viewportToImage(x, y, zoom, panX, panY);
    return [p.x, p.y];
  }
  function imageToViewport(x, y) {
    const p = geometry.imageToViewport(x, y, zoom, panX, panY);
    return [p.x, p.y];
  }

  /* P13: the overlay's coordinate space is CSS pixels (the context is
     dpr-scaled), so every scale factor here is the CSS size, not the backing
     store. On a 2x display the old code halved every gate position. */
  function viewSize() { return cssSize(canvas); }
  /* Frame pixels per CSS pixel of the fitted (unzoomed) view, [x, y]. Sent
     with every record start so processed.mkv draws its labels and lines at the
     size this view shows them. Null before the first frame has a size. */
  function overlayScale() {
    const d = streamDims(), { W, H } = viewSize();
    if (!W || !H || d.w <= 1 || d.h <= 1) return null;
    return [d.w / W, d.h / H];
  }

  function canvasToFrame(x, y) {
    const [imageX, imageY] = viewportToImage(x, y);
    const d = streamDims();
    const { W, H } = viewSize();
    return [Math.round(imageX * d.w / W), Math.round(imageY * d.h / H)];
  }
  function canvasPos(e) {
    const r = canvas.getBoundingClientRect();
    const { W, H } = viewSize();
    return [(e.clientX - r.left) * W / r.width, (e.clientY - r.top) * H / r.height];
  }

  // ── Wall detection debug ("Show wall detection") ────────────────────────
  // The server keeps what the last detection saw (GET /api/trackers/{n}/walls);
  // it changes only when the gates move or Fit to walls is pressed, so it is
  // polled gently while the box is ticked and drawn from the cache.
  function wallsShown() { return !!($("trk-show-walls") && $("trk-show-walls").checked); }

  function drawWallDebug(ctx, d, P) {
    ctx.save();
    ctx.lineWidth = 1; ctx.setLineDash([]);
    const path = (pts, close) => {
      ctx.beginPath();
      pts.forEach(([x, y], i) => { const p = P(x, y); i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1]); });
      if (close) ctx.closePath();
      ctx.stroke();
    };
    // where each method looked
    if (d.corridor && d.corridor.length === 4) {
      ctx.strokeStyle = "rgba(255,152,0,.4)"; ctx.setLineDash([2, 4]); path(d.corridor, true);
    }
    for (const pr of (d.profiles || [])) {
      ctx.strokeStyle = "rgba(0,229,255,.4)"; ctx.setLineDash([2, 4]); path(pr.strip, true);
    }
    ctx.setLineDash([]);
    // what the contour method saw: the outlines of the binarised corridor
    ctx.strokeStyle = "rgba(255,77,240,.9)";
    for (const c of (d.contours || [])) for (const poly of c.polys) if (poly.length > 1) path(poly, true);
    // the profile fit's edge samples
    for (const pr of (d.profiles || [])) {
      for (const k of ["tops", "bots"]) for (const [x, y, ok] of (pr[k] || [])) {
        const p = P(x, y);
        ctx.fillStyle = ok ? "rgba(0,229,255,.95)" : "rgba(255,50,50,.95)";
        ctx.beginPath(); ctx.arc(p[0], p[1], 2, 0, Math.PI * 2); ctx.fill();
      }
    }
    // every candidate's wall lines; the pair in use is drawn on top, solid
    const cands = [...(d.candidates || [])].sort((a, b) => a.chosen - b.chosen);
    for (const c of cands) {
      ctx.strokeStyle = c.chosen ? "#39ff14" : "rgba(255,152,0,.95)";
      ctx.lineWidth = c.chosen ? 2.5 : 1.5; ctx.setLineDash(c.chosen ? [] : [6, 4]);
      path(c.first, false); path(c.second, false);
      if (c.width != null) {
        const p = P(c.first[1][0], c.first[1][1]);
        ctx.fillStyle = ctx.strokeStyle; ctx.font = "11px monospace";
        ctx.fillText(`${c.tag} ${c.width.toFixed(0)}px`, p[0] + 4, p[1]);
      }
    }
    ctx.setLineDash([]); ctx.lineWidth = 1;
    // where the contour method's bright run began and ended
    for (const r of (d.runs || [])) for (const pt of [r.entry, r.exit]) if (pt) {
      const p = P(pt[0], pt[1]);
      ctx.fillStyle = "#ffe600"; ctx.beginPath(); ctx.arc(p[0], p[1], 4, 0, Math.PI * 2); ctx.fill();
    }
    ctx.restore();
  }

  function renderWallNotes() {
    const box = $("trk-wall-notes");
    if (!box) return;
    if (!wallsShown() || !wallDebug) { box.hidden = true; return; }
    const d = wallDebug, lines = [];
    if (d.detected === false) lines.push(...d.notes);
    else {
      lines.push(d.chosen ? `Using: ${d.chosen}` : "No walls found; the gates stay as drawn.");
      for (const c of (d.candidates || [])) lines.push(`  ${c.chosen ? "▶" : " "} ${c.tag}: ${c.width == null ? "?" : c.width.toFixed(1)} px wide`);
      for (const n of (d.notes || [])) lines.push(`✗ ${n}`);
    }
    box.textContent = lines.join("\n");
    box.hidden = false;
  }

  async function refreshWallDebug() {
    const t = trackersCache.find(x => x.name === selectedTracker);
    // The canvas is declared further down; a tick that lands before it exists
    // has nothing to draw on, and the next one (or the next frame) will.
    const repaint = () => { try { redrawCanvas(); } catch (e) { /* canvas not ready yet */ } };
    if (!wallsShown() || !t || t.type !== "array") { wallDebug = null; renderWallNotes(); repaint(); return; }
    try { wallDebug = { name: t.name, ...(await api("GET", `/api/trackers/${encodeURIComponent(t.name)}/walls`)) }; }
    catch (e) { wallDebug = null; }
    renderWallNotes(); repaint();
  }

  function syncWallDebugTimer() {
    clearInterval(wallTimer); wallTimer = null;
    if (wallsShown()) { refreshWallDebug(); wallTimer = setInterval(refreshWallDebug, 1000); }
    else refreshWallDebug();
  }

  function redrawCanvas() {
    syncCanvasSize();
    const { W: vw, H: vh } = viewSize();
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, vw, vh);
    const d = streamDims();
    const dx = vw / d.w, dy = vh / d.h;
    const drawPoint = (x, y) => imageToViewport(x * dx, y * dy);
    // existing gates: red untriggered, green when triggered
    ctx.lineWidth = 2; ctx.font = "12px monospace";
    // Stored geometry is in frame pixels; without the frame's size it would be
    // drawn at the preview's scale, i.e. somewhere it is not.
    (frameKnown() ? trackersCache : []).forEach(t => {
        if (t.type === "square") return;      // nowhere on the frame
        const gates = t.type === "array"
          ? [["start", t.start_gate], ["end", t.end_gate]]
          : [["", (t.gates || [])[0]]];
        const isFlashing = trackerIsFlashing(t);
        const color = isFlashing ? "#0f0" : "#f33";
        gates.forEach(([tag, g], i) => {
          if (!g || !g.point_a || !g.point_b) return;
          // P24: colour per gate, not per tracker. Previously one isFlashing
          // drove both lines, so a droplet crossing only the start gate lit the
          // end gate as well.
          const lit = gateIsFlashing(t, tag);
          const color = lit ? "#0f0" : "#f33";
          const [a, b] = [drawPoint(g.point_a[0], g.point_a[1]),
                           drawPoint(g.point_b[0], g.point_b[1])];
          ctx.strokeStyle = color;
          ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke();
          ctx.fillStyle = color;
          if (tag) {
            // Array gates share a y and sit close together: the tracker name goes
            // once above the line, each tag sits below its own gate on one row.
            ctx.font = "11px monospace";
            ctx.textAlign = "center";
            ctx.fillText(tag, (a[0] + b[0]) / 2, b[1] + 15);
            if (i === 0) {
              ctx.font = "12px monospace";
              ctx.textAlign = "left";
              // P24: the array tracker name goes green when a droplet is
              // detected, matching the line-gate behaviour. It never did,
              // because the array's pulse carried no edge and every lookup
              // missed, leaving the name permanently red.
              ctx.fillStyle = lit ? "#0f0" : color;
              ctx.fillText(t.name + (lit ? " ●" : ""), a[0] + 4, a[1] - 8);
            }
            ctx.textAlign = "left";
          } else {
            ctx.fillText(t.name + (isFlashing ? " ●" : ""), a[0] + 4, a[1] - 6);
          }
        });
        // Channel outline + per-droplet contours, in frame pixels, from the
        // same perspective transform the profile is read through.
        if (t.type === "array" && (t.quad || t.contours)) {
          if (t.quad && t.quad.length === 4) {
            ctx.strokeStyle = isFlashing ? "rgba(60,220,90,.9)" : "rgba(120,200,255,.75)";
            ctx.lineWidth = 1.5; ctx.setLineDash([7, 4]);
            ctx.beginPath();
            t.quad.forEach(([qx, qy], i) => {
              const p = drawPoint(qx, qy);
              i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1]);
            });
            ctx.closePath(); ctx.stroke(); ctx.setLineDash([]);
          }
          for (const c of (t.contours || [])) {
            if (!c.points || c.points.length < 3) continue;
            ctx.strokeStyle = "rgba(70,235,120,.95)"; ctx.lineWidth = 2;
            // Partial mode: a plug running off an end of the array is drawn
            // dashed, because the edge that would close it is not in view.
            ctx.setLineDash(c.partial ? [6, 4] : []);
            ctx.beginPath();
            c.points.forEach(([cx, cy], i) => {
              const p = drawPoint(cx, cy);
              i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1]);
            });
            ctx.closePath(); ctx.stroke();
            ctx.fillStyle = "rgba(255,214,92,.16)"; ctx.fill();
            ctx.lineWidth = 1; ctx.setLineDash([]);
          }
        }
        if (t.type === "array" && wallDebug && wallDebug.name === t.name && wallsShown()) {
          drawWallDebug(ctx, wallDebug, drawPoint);
        }
      });
    // histogram ROI (yellow dashed)
    if (histRoi && frameKnown()) {
      const a = drawPoint(histRoi[0], histRoi[1]);
      const b = drawPoint(histRoi[2], histRoi[3]);
      ctx.strokeStyle = "#ff0"; ctx.setLineDash([6, 4]);
      ctx.strokeRect(a[0], a[1], b[0] - a[0], b[1] - a[1]);
      ctx.setLineDash([]);
    }
    // live drawing (orange)
    ctx.strokeStyle = "#f80";
    if (drawMode === ISTATE.GATE_DRAW && gatePts.length === 1) {
      ctx.beginPath(); ctx.moveTo(gatePts[0][0], gatePts[0][1]); ctx.lineTo(lastMouse[0], lastMouse[1]); ctx.stroke();
    }
    // The start gate stays on screen while the end gate is being drawn. It used
    // to vanish, leaving the operator with no reference for where the run began
    // , the one thing they most need in order to place the exit correctly.
    if (drawMode === ISTATE.GATE_DRAW && pendingArray && pendingArray.start) {
      const [sax, say] = drawPoint(pendingArray.start.point_a[0], pendingArray.start.point_a[1]);
      const [sbx, sby] = drawPoint(pendingArray.start.point_b[0], pendingArray.start.point_b[1]);
      ctx.strokeStyle = "#3c6"; ctx.lineWidth = 2; ctx.setLineDash([7, 4]);
      ctx.beginPath(); ctx.moveTo(sax, say); ctx.lineTo(sbx, sby); ctx.stroke();
      ctx.setLineDash([]); ctx.lineWidth = 1;
      ctx.fillStyle = "#3c6"; ctx.font = "11px monospace";
      ctx.fillText("start", sax + 5, say - 6);
    }
    if (drawMode === ISTATE.ROI_DRAW && roiDrag) {
      const [x1, y1] = roiDrag.start, [x2, y2] = roiDrag.cur;
      ctx.strokeRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1));
    }
    if (frameKnown()) {
      const lines = measurements.slice();
      // The line being placed follows the mouse until its second click.
      if (drawMode === ISTATE.MEASURE && measurePending)
        lines.push([measurePending, measureEnd(measurePending, canvasToFrame(...lastMouse))]);
      lines.forEach(pts => drawMeasure(ctx, pts, drawPoint));
    }
  }
  function drawMeasure(ctx, pts, drawPoint) {
      const [a, b] = pts.map(p => drawPoint(p[0], p[1]));
      ctx.save();
      ctx.strokeStyle = "#fc6"; ctx.fillStyle = "#fc6"; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke();
      for (const p of [a, b]) { ctx.beginPath(); ctx.arc(p[0], p[1], 3, 0, 2 * Math.PI); ctx.fill(); }
      const label = measureLabel(pts[0], pts[1]);
      ctx.font = "13px monospace"; ctx.textAlign = "center";
      const mx = (a[0] + b[0]) / 2, my = (a[1] + b[1]) / 2 - 10;
      const w = ctx.measureText(label).width + 8;
      ctx.fillStyle = "rgba(0,0,0,.7)"; ctx.fillRect(mx - w / 2, my - 13, w, 18);
      ctx.fillStyle = "#fc6"; ctx.fillText(label, mx, my);
      ctx.restore();
  }
  // Alt held (Shift is the Z− jog): snap the second point to the nearest 0/45/90° direction from the first.
  let measureSnap = false;
  function measureEnd(a, b) {
    if (!measureSnap) return b;
    const dx = b[0] - a[0], dy = b[1] - a[1];
    const s = Math.round(Math.atan2(dy, dx) / (Math.PI / 4)) * (Math.PI / 4);
    const len = dx * Math.cos(s) + dy * Math.sin(s);
    return [a[0] + len * Math.cos(s), a[1] + len * Math.sin(s)];
  }
  for (const ev of ["keydown", "keyup"]) window.addEventListener(ev, e => {
    if (e.key !== "Alt") return;
    measureSnap = ev === "keydown";
    if (drawMode !== ISTATE.MEASURE) return;
    e.preventDefault();  // keep Alt from focusing the browser menu bar
    if (measurePending) redrawCanvas();
  });
  // Distance in frame px, converted with the selected magnification's µm/px.
  function measureLabel(p, q) {
    const px = Math.hypot(q[0] - p[0], q[1] - p[1]);
    const k = optics && optics.um_per_px[optics.magnification];
    return k > 0 ? `${(px * k).toFixed(2)} µm  (${px.toFixed(1)} px)`
                 : `${px.toFixed(1)} px · ${optics ? optics.magnification + " " : ""}not calibrated`;
  }
  canvas.addEventListener("mousedown", async e => {
    const [x, y] = canvasPos(e);
    // Ctrl temporarily overrides whatever a click would otherwise do, so the
    // operator can pan to a better vantage point mid-placement without having to
    // cancel the gate they are drawing. Space was the original idea, but Space
    // is the stage Z+ jog and still is.
    if (panOverrideHeld) { startPanOverride(e); return; }
    if (!drawMode) {
      const g = hitGate(x, y);
      if (g) { openTracker(g.t.name); return; }
      startPan(e);
      return;
    }
    if (drawMode === ISTATE.MEASURE) {
      if (e.button !== 0) return;  // right-click is delete, not a point
      if (!(await ensureFrameDims())) { toast("No frame size from the server yet", "err"); return; }
      const p = canvasToFrame(x, y);
      if (!measurePending) measurePending = p;
      else {
        measureSnap = e.altKey;
        measurements.push([measurePending, measureEnd(measurePending, p)]);
        measurePending = null;
      }
      redrawCanvas();
      return;
    }
    if (drawMode === ISTATE.GATE_DRAW) {
      gatePts.push([x, y]);
      if (gatePts.length === 2) {
        if (!InteractionState.isValidGateLine(gatePts[0], gatePts[1], MIN_GATE_LENGTH_PX)) {
          gatePts = [];
          toast("Gate too short , click two separated points", "err");
          return;
        }
        if (!(await ensureFrameDims())) {
          gatePts = [];
          toast("No frame size from the server yet, draw the gate again in a moment", "err");
          return;
        }
        const [ax, ay] = canvasToFrame(...gatePts[0]);
        const [bx, by] = canvasToFrame(...gatePts[1]);
        if (pendingArray) {
          const drawn = newGate([ax, ay], [bx, by]);
          // Redraw is a single-gate operation: only the armed gate is replaced,
          // the other one is carried over untouched. Creation still needs both.
          if (pendingArray.redraw) {
            const redraw = pendingArray.redraw;
            const t = { ...pendingArray.existing,
                        [redraw]: { ...drawn, name: redraw === "start_gate" ? "Start" : "End" } };
            delete t.roi;
            gatePts = [];
            exitDrawMode();
            try {
              await api("PUT", "/api/trackers", {
                trackers: trackersCache.map(x => (x.name === t.name ? t : x)) });
              toast(`${t.name} ${redraw === "start_gate" ? "start" : "end"} gate updated`, "ok");
              await loadTrackers();
              openTracker(t.name);
            } catch (e) { toast(`Array tracker: ${e.message}`, "err"); }
            return;
          }
          // Array creation: the first line is the start gate, the second is the
          // end gate. Stay in the draw state between the two so the user gets a
          // clear "now the end gate" prompt instead of losing the context.
          if (!pendingArray.start) {
            pendingArray.start = drawn;
            gatePts = [];
            toast("Array: now draw the END gate across the channel exit");
            return;
          }
          const done = pendingArray;
          done.end = drawn;
          gatePts = [];
          exitDrawMode();
          await createArrayTracker(done);
          return;
        }
        if (gateEditName) await saveGatePoints(gateEditName, ax, ay, bx, by);
        else await createTrackerWithGate(nextTrackerName("Tracker"), ax, ay, bx, by);
        exitDrawMode();
      }
    } else if (drawMode === ISTATE.ROI_DRAW) {
      roiDrag = { start: [x, y], cur: [x, y] };
    }
  });
  canvas.addEventListener("mousemove", e => {
    lastMouse = canvasPos(e);
    measureSnap = e.altKey;
    if (drawMode === ISTATE.ROI_DRAW && roiDrag) roiDrag.cur = lastMouse;
    if (panDrag) { doPan(e); return; }
    if (drawMode) redrawCanvas();
  });
  window.addEventListener("mouseup", async e => {
    panDrag = null;
    if (drawMode === ISTATE.PAN) setInteractionState(null);
    if (drawMode === ISTATE.ROI_DRAW && roiDrag) {
      if (!(await ensureFrameDims())) {
        toast("No frame size from the server yet, draw the ROI again in a moment", "err");
        exitDrawMode();
        return;
      }
      const bounds = InteractionState.rectBounds(canvasToFrame(...roiDrag.start),
                                                  canvasToFrame(...roiDrag.cur));
      if (InteractionState.isValidRect(bounds, MIN_ROI_FRAME_PX, MIN_ROI_FRAME_PX)) {
        try { await api("POST", "/api/histogram/roi", { roi: bounds }); setRoi(bounds); }
        catch (err) { toast(`ROI: ${err.message}`, "err"); }
      } else {
        toast("ROI too small , drag a larger rectangle", "err");
      }
      exitDrawMode();
    }
  });
  window.addEventListener("keydown", e => { if (e.key === "Escape") exitDrawMode(); });

  function exitDrawMode() {
    // pendingArray must be cleared here too. Leaving it set leaks an armed array
    // draw into the *next* one: a cancelled array (Escape) or any exit before the
    // second gate would make a later plain gate draw take the array path instead
    // of creating a line gate.
    drawMode = null; gatePts = []; roiDrag = null; gateEditName = null;
    pendingArray = null;
    measurePending = null;
    $("btn-measure").setAttribute("aria-pressed", "false");
    canvas.style.cursor = "default";
    redrawCanvas();
  }

  $("btn-measure").addEventListener("click", () => {
    if (drawMode === ISTATE.MEASURE) { exitDrawMode(); return; }
    if (!setInteractionState(ISTATE.MEASURE)) { toast("Finish the current drawing first (Esc)", "err"); return; }
    $("btn-measure").setAttribute("aria-pressed", "true");
    canvas.style.cursor = "crosshair";
    $("stream-container").focus();
  });
  // Right-click on a measurement line deletes it (any mode).
  canvas.addEventListener("contextmenu", e => {
    if (!measurements.length || !frameKnown()) return;
    const [x, y] = canvasPos(e);
    const [ix, iy] = viewportToImage(x, y);
    const d = streamDims(), { W, H } = viewSize();
    const sx = W / d.w, sy = H / d.h;
    const i = measurements.findIndex(([a, b]) =>
      distToSeg(ix, iy, a[0] * sx, a[1] * sy, b[0] * sx, b[1] * sy) < 8 / zoom);
    if (i < 0) return;
    e.preventDefault();
    measurements.splice(i, 1);
    redrawCanvas();
  });

  function beginGateDraw(editName) {
    if (!setInteractionState(ISTATE.GATE_DRAW)) return;
    gateEditName = editName || null;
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
                threshold: 128, inverted: false, edge_trigger: "rising" }],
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
    if (!selectedTracker) return;
    const t = trackersCache.find(x => x.name === selectedTracker);
    if (t && t.type === "array") {
      // The per-gate Redraw buttons are the single-gate path; this header button
      // would only re-run the two-gate flow the user is trying to avoid.
      $("btn-trk-edit-start").click();
    } else {
      beginGateDraw(selectedTracker);
    }
  });
  $("btn-trk-edit-start").addEventListener("click", () => {
    const t = trackersCache.find(x => x.name === selectedTracker);
    if (!t) return;
    // `redraw` arms exactly one gate; the two-gate creation flow is a
    // different code path, so pressing Redraw never asks for the other gate.
    pendingArray = { name: t.name, start: null, end: null, existing: t, redraw: "start_gate" };
    if (!setInteractionState(ISTATE.GATE_DRAW)) return;
    canvas.style.cursor = "crosshair";
    toast("Redraw the START gate");
  });
  $("btn-trk-edit-end").addEventListener("click", () => {
    const t = trackersCache.find(x => x.name === selectedTracker);
    if (!t) return;
    pendingArray = { name: t.name, start: null, end: null, existing: t, redraw: "end_gate" };
    if (!setInteractionState(ISTATE.GATE_DRAW)) return;
    canvas.style.cursor = "crosshair";
    toast("Redraw the END gate");
  });

  // ── histogram pane ───────────────────────────────────────
  $("btn-hist-roi").addEventListener("click", () => {
    if (!setInteractionState(ISTATE.ROI_DRAW)) return;
    canvas.style.cursor = "crosshair";
    toast("Drag a rectangle on the stream to set the ROI");
  });
  $("btn-hist-clear").addEventListener("click", async () => {
    try {
      await api("POST", "/api/histogram/roi", { roi: null });
      setRoi(null);
      setMsg($("hist-status"), "ROI cleared", "ok");
    } catch (e) { toast(`ROI: ${e.message}`, "err"); }
  });
  // P24: the mask is enabled by the Histogram Mask card's own checkbox, which is
  // bound in renderFilters along with every other card control.
  //
  // The plot's +/- collapse header is GONE: the plot now lives inside the card,
  // which has its own +/- beside the gear. Two collapsible wrappers around one
  // plot meant two ways to hide it and no reason for either.

  // P20: hist-log, fd-enable, fd-delta and fd-thresh moved out of the histogram
  // and onto their own filter cards, which drive them through applyFilter().

  async function applyFilterDirect(name, enabled, params) {
    try { await api("POST", "/api/filters/set", { name, enabled, params: params || {} }); loadFilters(); }
    catch (e) { toast(`Filter ${name}: ${e.message}`, "err"); }
  }

  let histPollInFlight = false;
  setInterval(async () => {
    const pane = document.querySelector('.mini-pane[data-pane="filters"]');
    if (!pane || !pane.classList.contains("active")) return;
    if (histPollInFlight) return;  // never queue behind a slow poll
    histPollInFlight = true;
    try {
      const d = await api("GET", "/api/histogram");
      // P20: adopt the server's ROI whenever it differs. The server restores a
      // persisted ROI at startup, so without this the scope switches stayed
      // greyed out for the whole session even though an ROI was live.
      if (JSON.stringify(d.roi || null) !== JSON.stringify(histRoi || null)) setRoi(d.roi || null);
      const bins = d.bins;
      const { W, H, ctx } = fitCanvas(els.histCanvas);
      ctx.clearRect(0, 0, W, H);
      ctx.fillStyle = "#2af";
      const maxV = Math.max(...bins, 1);
      for (let i = 0; i < 256; i++) {
        const bh = (bins[i] / maxV) * (H - 2);
        ctx.fillRect((i / 256) * W, H - bh, W / 256, bh);
      }
      // The mask range comes from the Histogram Mask card, so the shading always
      // matches the numbers the filter is actually using.
      const { min: mn, max: mx } = histRange();
      // Shade the excluded bands. With the counts now stable, the shading is
      // what tells you which peaks survive the mask.
      ctx.fillStyle = "#ffffff10";
      ctx.fillRect(0, 0, (mn / 256) * W, H);
      ctx.fillRect(((mx + 1) / 256) * W, 0, W, H);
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
    } catch (e) {} finally { histPollInFlight = false; }
  }, 33);

  // ── Timings panel ───────────────────────────────────────────
  /* Read-only latency breakdown of the capture thread, polled at 30 Hz.
     Deliberately has no controls: a diagnostic that can change what it measures
     is not a diagnostic. The DOM is built once per source shape and only the
     numbers are rewritten; rebuilding a table 30 times a second is unreadable
     and would reset the scroll position on every tick.

     "Did not run" is rendered as a word, never as 0.00 and never as a
     decorative glyph. An em dash read as styling, so a row saying nothing
     looked designed rather than saying nothing. renderTimings() names the
     situation precisely (n/a, off, idle); this is the last-resort fallback. */
  const DASH = "n/a";
  const timBuilt = new Set(); // group names already laid out
  const timRows = new Map();  // "group key" -> {msEl, maxEl, tr}
  let timSig = "";            // shape of the table; drives the rebuild
  // Data keys, which are also the group names the server records under. They
  // are not all shown verbatim: "Publish" is the frame being handed to the
  // display, the recorder and the trackers, which is what "Output" says to
  // someone who did not write the bus.
  const TIM_GROUPS = ["Capture", "Filters", "Tracking", "Publish", "Recording"];
  const TIM_GROUP_LABEL = { Publish: "Output" };

  function fmtMs(v) {
    if (v === null || v === undefined) return DASH;
    // Fixed two decimals at every magnitude. This used to drop to one decimal
    // above 10 ms, so a value crossing that boundary changed width and the
    // column visibly jittered as the numbers moved. A column of readings that
    // line up can be scanned; one that reflows cannot.
    return v.toFixed(2);
  }

  // The two closing rows. Kept as rows rather than a sentence above the table
  // so the figures sit in the same column as everything they are derived from.
  function buildSummaryRow(tb, key, label) {
    const tr = document.createElement("tr");
    tr.className = "tim-row tim-total";
    const name = document.createElement("td");
    name.textContent = label;
    const ms = document.createElement("td");
    ms.className = "num";
    ms.textContent = DASH;
    const mx = document.createElement("td");
    mx.className = "num";
    tr.append(name, ms, mx);
    tr.dataset.timKey = key;
    tb.appendChild(tr);
    timRows.set("\0" + key, { tr, msEl: ms, maxEl: mx });
  }

  function buildTimRow(group, key, label) {
    const tb = $("tim-groups");
    const tr = document.createElement("tr");
    tr.className = "tim-row";
    const name = document.createElement("td");
    name.textContent = label;
    const ms = document.createElement("td");
    ms.className = "num";
    ms.textContent = DASH;
    const mx = document.createElement("td");
    mx.className = "num";
    mx.textContent = DASH;
    tr.append(name, ms, mx);
    // Stable hook for tests and for the browser console. The key is the
    // internal name, so a check can find the row for "histogram_mask" even
    // though it is labelled "Histogram Mask" on screen, which also proves the
    // label mapping is applied rather than leaking the identifier.
    tr.dataset.timKey = group + ":" + key;
    tb.appendChild(tr);
    timRows.set(group + " " + key, { tr, msEl: ms, maxEl: mx });
  }

  function renderTimings(d) {
    const tb = $("tim-groups");
    if (!tb) return;
    // Frame time only. The rate lives on the frame bar as "measured / ceiling",
    // because that is the only place both numbers are visible together, and a
    // "fps" derived here from 1/total_ms was meaningless: total_ms includes the
    // blocking wait for the next frame, so its reciprocal is not a rate. It
    // read 191 fps on a camera doing 165.6.
    const fps = $("tim-fps");
    if (fps) {
      fps.textContent = d.total_ms > 0
        ? `${d.total_ms.toFixed(2)} ms/frame`
        : "n/a ms/frame";
    }
    const src = $("tim-source");
    if (src) src.textContent = d.source === "video" ? "file source" : "live camera";

    // The table is REBUILT whenever the set of rows changes, and only its text
    // is updated when it does not.
    //
    // Appending rows as they first appeared was the ordering bug: a filter
    // enabled for the first time was appended to the end of the tbody, so it
    // rendered below Publish, under a group header that had nothing to do with
    // it. The rows are nested (a Filters roll-up contains the per-filter rows),
    // so the order is only correct if it is produced in a single pass over
    // TIM_GROUPS. Rebuilding is a few dozen elements and happens only when the
    // shape changes, not 30 times a second.
    const sig = (d.rows || []).map(r => r.group + ":" + r.key).join("|");
    if (sig !== timSig) {
      timSig = sig;
      tb.textContent = "";
      timRows.clear();
      for (const g of TIM_GROUPS) {
        const rows = (d.rows || []).filter(r => r.group === g);
        if (!rows.length) continue;
        const head = document.createElement("tr");
        head.className = "tim-grouphdr";
        const th = document.createElement("td");
        th.colSpan = 3; th.textContent = TIM_GROUP_LABEL[g] || g;
        head.appendChild(th);
        tb.appendChild(head);
        for (const r of rows) buildTimRow(g, r.key, r.label);
      }
      buildSummaryRow(tb, "sum", "Sum");
      buildSummaryRow(tb, "headroom", "Headroom");
    }

    for (const r of (d.rows || [])) {
      const el = timRows.get(r.group + "\0" + r.key);
      if (!el) continue;
      // Four distinct states, because "not applicable" and "costless" are
      // different facts and so are "not running" and "never started":
      //   n/a   this stage cannot run on the current source at all
      //   off   it applies, it ran, and it has stopped (a disabled filter)
      //   idle  it applies and is enabled but has not run yet
      //   <ms>  it is running
      // Freezing the last number after a filter is disabled was the specific
      // failure: it read as "this still costs 0.222 ms".
      if (!r.applies) {
        el.msEl.textContent = "n/a";
        el.maxEl.textContent = "";
      } else if (r.live === false) {
        const idle = (r.ms === null || r.ms === undefined);
        el.msEl.textContent = idle ? "idle" : "off";
        el.maxEl.textContent = "";
      } else {
        el.msEl.textContent = fmtMs(r.ms);
        el.maxEl.textContent = fmtMs(r.max);
      }
      el.tr.classList.toggle("off", r.applies && r.live === false);
      el.tr.classList.toggle("na", !r.applies);
      // The server's note is PREPENDED to the state, never replaced by it. This
      // assignment used to be a plain overwrite of tr.title, which meant a row
      // carrying a note (the two source rows) lost it the moment it went to
      // "not running" - precisely the state where an operator is most likely to
      // be asking what the row means.
      const state = !r.applies ? "Not applicable to the current source"
        : r.live === false ? "Not running" : "";
      el.tr.title = r.note ? (state ? `${r.note} (${state})` : r.note) : state;
    }

    // Sum and headroom, as rows rather than as a sentence. A prose summary of
    // the same three numbers was removed as too wordy, and a number whose
    // decimal places shift with its magnitude is hard to read at a glance;
    // fmtMs is fixed-width for the same reason.
    //
    // These two are a PAIR and are titled as one: sum + headroom is the frame
    // interval. They used to disagree with that arithmetic by whatever the
    // source row cost, because Sum included the file decode that Headroom
    // excluded. An operator checking the numbers by hand got a different answer
    // from the panel and had no way to tell which was wrong.
    const EXCLUDES_SOURCE =
      "Source capture and decode are excluded: they belong to the camera or " +
      "file, not to the processing pipeline. Hover the Capture rows for why.";
    const sumEl = timRows.get("\0sum");
    if (sumEl) {
      // `!= null`, NOT `> 0`. The capture thread's own work beyond the source
      // is now genuinely near zero, so `> 0` rendered a real 0.00 measurement
      // as "n/a" -- which says the pipeline is not applicable rather than that
      // it costs nothing. Those are different facts and the panel's whole
      // em-dash rule is about not conflating them.
      sumEl.msEl.textContent = d.sum_ms != null ? fmtMs(d.sum_ms) : DASH;
      sumEl.maxEl.textContent = "";
      sumEl.tr.title = "All processing time this frame, excluding source " +
        "capture and decode. Added to Headroom this is the frame interval. " +
        EXCLUDES_SOURCE;
    }
    const hrEl = timRows.get("\0headroom");
    if (hrEl) {
      const ok = d.headroom_ms >= 0;
      hrEl.msEl.textContent = d.allowance_ms > 0
        ? (d.headroom_ms > 0 ? "+" : "") + fmtMs(d.headroom_ms) : DASH;
      hrEl.maxEl.textContent = "";
      hrEl.tr.classList.toggle("warn", !ok);
      hrEl.tr.title = d.allowance_ms > 0
        ? `Frame interval ${d.allowance_ms.toFixed(2)} ms minus Sum ` +
          `${d.sum_ms.toFixed(2)} ms, so this is what is left before frames ` +
          `start being dropped. ` + EXCLUDES_SOURCE
        : "Source rate unknown";
    }

    const stale = $("tim-stale");
    if (stale) stale.textContent = d.stale_s < 0 ? "Waiting for the first frame\u2026"
      : d.stale_s > 2 ? `No new frames for ${d.stale_s.toFixed(1)} s` : "";
  }

  // Per-filter cost, right-aligned in each Filter Order row. textContent only ,
  // see the comment at renderFilters() where these spans are created.
  function updateFilterTimings(d) {
    const rows = d.rows || [];
    for (const r of rows) {
      if (r.group !== "Filters") continue;
      // The server keys ROI-scoped filters as "name (roi)"; the list row knows
      // only the bare name, so match on the prefix. Global and ROI rows for the
      // same filter are distinct rows in the panel, but the list has one row,
      // so it shows whichever is currently costing more , the number the
      // operator can act on.
      const base = r.key.replace(/\s*\(roi\)$/, "");
      const el = document.querySelector(`.dnd-ms[data-ms-for="${base}"]`);
      if (!el) continue;
      const enabled = filterDefs.find(f => f.name === base)?.enabled;
      el.textContent = !enabled ? DASH : fmtMs(r.ms);
    }
  }

  let timPollInFlight = false;
  setInterval(async () => {
    // Poll when EITHER the Timings panel OR the Filter Order list is on screen.
    //
    // This was gated on the Recording pane alone, which meant the per-filter
    // costs in the Filter Order list only updated while the operator was looking
    // at the Recording tab , i.e. exactly never, because the list is on the
    // Filters tab. The numbers were frozen at an em-dash on the one screen they
    // were built for. A browser check is what caught it; the API and the source
    // both looked correct, since the endpoint and the strip logic were fine and
    // only the GATE was wrong.
    const rec = document.querySelector('.mini-pane[data-pane="recording"]');
    const fil = document.querySelector('.mini-pane[data-pane="filters"]');
    const recVisible = rec && rec.classList.contains("active");
    const filVisible = fil && fil.classList.contains("active");
    if (!recVisible && !filVisible) return;
    if (timPollInFlight) return;   // never queue behind a slow poll
    timPollInFlight = true;
    try {
      const d = await api("GET", "/api/timings");
      if (recVisible) renderTimings(d);
      if (filVisible) updateFilterTimings(d);
    } catch (e) { /* server not up yet; the next tick retries */ }
    finally { timPollInFlight = false; }
  }, 33);

  // ── console ────────────────────────────────────────────────
  // /ws/console replays the last 250 entries on connect and then streams live,
  // so it is the single source of truth here. Fetching /api/logs as well would
  // duplicate every historical line.
  const consoleState = { entries: [], paused: false, ws: null, history: [], historyIdx: -1 };
  let commandCatalog = [];

  function logPasses(e) {
    if ($("console-errors").checked && e.level !== "ERROR") return false;
    const cat = $("console-filter").value;
    return !cat || e.category === cat;
  }

  /* P15: the mini console is a SECOND VIEW of the same log stream, not a second
     stream. `addLogLine` writes to every registered feed, so there is still one
     websocket and one `consoleState.entries` , a second connection would replay
     the same 250 lines twice and double every filter/category decision. */
  const consoleFeeds = () => [...document.querySelectorAll(".console-feed")];

  function addLogLine(e) {
    for (const feed of consoleFeeds()) {
      const row = document.createElement("div");
      row.className = "log-row lvl-" + String(e.level || "info").toLowerCase();
      for (const [cls, text] of [["log-time", (e.timestamp || "").slice(11, 23)],
                                 ["log-cat", e.category || ""],
                                 ["log-msg", e.message || ""]]) {
        const span = document.createElement("span");
        span.className = cls;
        span.textContent = text;
        row.appendChild(span);
      }
      feed.appendChild(row);
      while (feed.children.length > 1000) feed.firstChild.remove();
      if (!consoleState.paused) feed.scrollTop = feed.scrollHeight;
    }
  }

  function appendLog(entry) {
    consoleState.entries.push(entry);
    if (consoleState.entries.length > 2000) consoleState.entries.shift();
    refreshCategories();
    if (logPasses(entry)) addLogLine(entry);
    // P15: the floating panel's header shows the same live tally, so it is
    // legible when collapsed to a title bar. Throttled, because this runs per
    // log line and a textContent write per line is pure layout churn.
    //
    // A throttle that only writes on the LEADING edge leaves the header showing
    // the count from the first line of a burst forever ("1 lines" next to 5
    // rows). So the last value of a burst is flushed on a trailing timer.
    const paint = () => {
      const s = $("mini-console-count");
      if (!s) return;
      const n = consoleState.entries.length;
      s.textContent = `${n} line${n === 1 ? "" : "s"}`;
    };
    const now = performance.now();
    if (now - (miniState.lastCount || 0) > 250) {
      miniState.lastCount = now;
      paint();
    } else if (!miniState.countTimer) {
      miniState.countTimer = setTimeout(() => {
        miniState.countTimer = null;
        miniState.lastCount = performance.now();
        paint();
      }, 250);
    }
  }

  function renderFeed() {
    for (const feed of consoleFeeds()) {
      feed.textContent = "";
      for (const e of consoleState.entries) if (logPasses(e)) addLogLine(e);
    }
  }

  function refreshCategories() {
    const sel = $("console-filter");
    const want = [...new Set(consoleState.entries.map(e => e.category).filter(Boolean))].sort();
    const have = [...sel.options].map(o => o.value).filter(Boolean);
    if (want.join("|") === have.join("|")) return;
    const cur = sel.value;
    sel.textContent = "";
    const all = document.createElement("option");
    all.value = ""; all.textContent = "All categories";
    sel.appendChild(all);
    for (const c of want) {
      const o = document.createElement("option");
      o.value = c; o.textContent = c;
      sel.appendChild(o);
    }
    sel.value = want.includes(cur) ? cur : "";
  }

  function connectConsole() {
    if (consoleState.ws) return;
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws/console`);
    ws.onmessage = ev => {
      if (ev.data instanceof Blob) return;
      try { appendLog(JSON.parse(ev.data)); } catch (e) {}
    };
    ws.onclose = () => { consoleState.ws = null; setTimeout(connectConsole, 1500); };
    consoleState.ws = ws;
  }

  async function loadCommandCatalog() {
    try {
      commandCatalog = (await api("GET", "/api/commands")).commands || [];
      renderCommandCatalog();
      renderScriptPalette();   // same registry feeds the script editor's palette
      // The catalog arriving is what makes command-name linting possible, so
      // re-lint whatever is already open in the editor.
      if (scriptCM) scriptCM.performLint();
    } catch (e) { setMsg($("console-status"), e.message, "err"); }
  }

  function renderCommandCatalog() {
    const q = $("console-palette-filter").value.trim().toLowerCase();
    const list = $("console-command-list");
    list.textContent = "";
    for (const c of commandCatalog) {
      if (q && !c.name.includes(q) && !c.summary.toLowerCase().includes(q)) continue;
      const li = document.createElement("li");
      const b = document.createElement("button");
      b.type = "button";
      const nm = document.createElement("strong"); nm.textContent = c.name;
      const sm = document.createElement("small"); sm.textContent = c.summary;
      const ex = document.createElement("code"); ex.textContent = JSON.stringify(c.example);
      b.append(nm, sm, ex);
      b.addEventListener("click", () => {
        $("console-input").value = c.name;
        $("console-input").focus();
      });
      li.appendChild(b);
      list.appendChild(li);
    }
  }

  /* P15: the runner is parameterised by input/status element so the floating
     console reuses it verbatim. A second copy would drift , the two would end
     up with different history and error handling, and the shared up/down recall
     would only work in one of them. */
  async function runConsoleCommand(inputEl, statusEl) {
    const input = inputEl || $("console-input");
    const status = statusEl || $("console-status");
    const text = input.value.trim();
    if (!text) return;
    try {
      const r = await api("POST", "/api/console/command", { input: text });
      consoleState.history.unshift(text);
      consoleState.history = consoleState.history.slice(0, 50);
      consoleState.historyIdx = -1;
      input.value = "";
      setMsg(status, `Ran ${r.count || 1} command(s)`, "ok");
    } catch (e) { setMsg(status, e.message, "err"); }
  }

  function recallHistory(step, inputEl) {
    const h = consoleState.history;
    if (!h.length) return;
    const input = inputEl || $("console-input");
    if (consoleState.historyIdx === -1) consoleState.historyIdx = 0;
    else consoleState.historyIdx = Math.max(0, Math.min(h.length - 1, consoleState.historyIdx + step));
    input.value = h[consoleState.historyIdx];
  }

  function setupConsole() {
    $("btn-console-run").addEventListener("click", runConsoleCommand);
    $("console-input").addEventListener("keydown", e => {
      if (e.key === "Enter") { e.preventDefault(); runConsoleCommand(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); recallHistory(1); }
      else if (e.key === "ArrowDown") { e.preventDefault(); recallHistory(-1); }
    });
    $("console-filter").addEventListener("change", renderFeed);
    $("console-errors").addEventListener("change", renderFeed);
    $("console-follow").addEventListener("change", e => {
      consoleState.paused = !e.target.checked;
      if (!consoleState.paused) for (const f of consoleFeeds()) f.scrollTop = f.scrollHeight;
    });
    $("btn-console-clear").addEventListener("click", async () => {
      consoleState.entries = [];
      // Every feed, not just the tab's: Clear that empties one view while the
      // floating one keeps its backlog is worse than not clearing at all.
      for (const feed of consoleFeeds()) feed.textContent = "";
      try { await api("DELETE", "/api/logs"); } catch (e) {}
    });
    $("console-palette-filter").addEventListener("input", renderCommandCatalog);
    connectConsole();
    loadCommandCatalog();
  }

  // ── P15: floating mini console ───────────────────────────────
  /* A floating window onto the SAME log stream, not a second stream. It reuses
     consoleState, logPasses and runConsoleCommand, so the filters, the category
     list and the command history behave identically in both places. */
  const MINI_KEY = "maldi.miniConsole";
  const MINI_MIN_W = 320, MINI_MIN_H = 180;
  const miniState = { open: false, collapsed: false, pos: null, size: null };

  function miniSave() {
    try {
      localStorage.setItem(MINI_KEY, JSON.stringify({
        open: miniState.open, collapsed: miniState.collapsed,
        pos: miniState.pos, size: miniState.size }));
    } catch (e) { /* private mode / quota: the panel still works, just forgets */ }
  }
  function miniLoad() {
    try {
      const s = JSON.parse(localStorage.getItem(MINI_KEY) || "null");
      if (s && typeof s === "object") {
        miniState.open = !!s.open; miniState.collapsed = !!s.collapsed;
        miniState.pos = (s.pos && Number.isFinite(s.pos.x) && Number.isFinite(s.pos.y)) ? s.pos : null;
        // A stored size from a bigger screen could exceed this one, so it is
        // validated for shape here and clamped against the viewport in
        // miniSize(), which is the only place that knows the current bounds.
        miniState.size = (s.size && Number.isFinite(s.size.w) && Number.isFinite(s.size.h))
          ? s.size : null;
      }
    } catch (e) { /* corrupt value: fall back to the defaults above */ }
  }

  // Clamp the stored/requested size into what the viewport can actually show.
  // A size saved on a 4K window would otherwise be unusable on a laptop, with
  // the bottom-right grip off-screen and the panel effectively stuck.
  function miniSize() {
    const maxW = Math.max(MINI_MIN_W, window.innerWidth - 24);
    const maxH = Math.max(MINI_MIN_H, window.innerHeight - 24);
    const w = Math.round(Math.min(maxW, Math.max(MINI_MIN_W, miniState.size?.w ?? 460)));
    const h = Math.round(Math.min(maxH, Math.max(MINI_MIN_H, miniState.size?.h ?? 300)));
    return { w, h, maxW, maxH };
  }

  function miniSizeApply() {
    const { w, h } = miniSize();
    const panel = $("mini-console");
    panel.style.width = `${w}px`;
    panel.style.height = `${h}px`;
  }

  // Clamp into the viewport. A stored position from a bigger screen would put
  // the panel off-screen with no way to drag it back, since the drag handle
  // starts where the (invisible) window is.
  function miniPlace() {
    const panel = $("mini-console");
    const { w, h } = miniSize();
    miniSizeApply();
    let x = miniState.pos?.x, y = miniState.pos?.y;
    if (!Number.isFinite(x) || !Number.isFinite(y)) {
      // First open: sit just under the show button, so the panel erupts from the
      // control that summoned it. The button lives in the header, so bottom-right
      // (the old default) put the origin ~1300px away and the panel appeared to
      // fly across the screen from nowhere.
      // The button is measured through miniButtonBox(), not a raw rect: it has
      // a hover transform, and the pointer is still on it after a click, so the
      // rect was a few pixels larger and the very first open parked the panel
      // somewhere slightly different from every later one. It returns null when
      // display:none, which is also the case on a reload restore -- there is no
      // stored position and no visible button, so fall back to its CSS spot.
      const b = miniButtonBox();
      if (b) {
        x = Math.max(8, Math.min(b.x + b.w - w, window.innerWidth - w - 8));
        y = Math.max(8, Math.min(b.y + b.h + 8, window.innerHeight - 64));
      } else {
        x = window.innerWidth - w - 33;
        y = window.innerHeight - h - 33;
      }
    }
    x = Math.min(Math.max(8, x), Math.max(8, window.innerWidth - w - 8));
    // Clamp against the panel's OWN height, not a fixed 64px. The old constant
    // was enough to keep a collapsed title bar on screen, but it let an expanded
    // panel hang off the bottom , measured at top 936 with a 300px height on a
    // 1000px window, which put the resize grip at y=1227, off-screen and
    // therefore ungrabbable.
    y = Math.min(Math.max(8, y), Math.max(8, window.innerHeight - h - 8));
    panel.style.left = `${Math.round(x)}px`;
    panel.style.top = `${Math.round(y)}px`;
  }

  /* P24: the vortex, as the reference actually does it.

     The reference (a React widget) warps every vertex of the window on an SVG
     path. Its map, per point P, about the button centre C:

         base = C + (P - C) * p
         th   = (1 - p) * TWIST * (1 - |base - C| / maxDim)
         out  = C + Rot(th) * (base - C)

     The `1 - d/maxDim` factor is the entire look: points near the button spin
     almost the full TWIST while distant points barely move, so the window
     SHEARS. Applying one angle to the whole panel (which is what the previous
     rotate3d+skew version did) tumbles it like a rigid card, which is why
     retuning it never converged on the reference.

     CSS cannot warp per-vertex, so the panel is sliced into N horizontal bands
     and each band gets its OWN th, evaluated at that band's centre. Both
     operations are still about the same point C, so one transform per band
     reproduces the map exactly (see the style.css block for the algebra).

     Both ends are read from LAYOUT offsets, never getBoundingClientRect(): a
     rect read mid-warp returns the TRANSFORMED box. The show button is
     display:none while the panel is open, so its centre is cached while it is
     actually visible and reused afterwards. */
  let miniButtonCentre = null;
  function miniButtonBox() {
    const b = $("mini-console-show");
    if (b.offsetWidth === 0 || b.offsetHeight === 0) return null;
    const box = { x: b.offsetLeft, y: b.offsetTop, w: b.offsetWidth, h: b.offsetHeight };
    miniButtonCentre = { x: box.x + box.w / 2, y: box.y + box.h / 2 };
    return box;
  }

  // TWIST is the reference's default of 45 degrees (its slider goes to 720, but
  // 45 is what reads as a vortex rather than a windmill; the reference's own
  // screenshots are captured at 45).
  const WARP_TWIST = 45;
  const WARP_MS = 300;
  // True while p is between 0 and 1, so miniRender() keeps the stage alive and
  // a second close cannot stack a second flight.
  let miniWarping = false;
  let miniWarpRAF = 0;
  let miniWarpSeq = 0;      // flight id, so a superseded caller knows to stand down
  let miniWarpSettle = null; // resolve() of the live flight, if any

  /* The reference's easing, verbatim. easeInOutCubic is SYMMETRIC about t=0.5,
     which is what makes the close an exact time-reverse: playing p from 1 to 0
     retraces the identical path p took from 0 to 1. A CSS transition cannot
     give this, because a cubic-bezier is not symmetric -- reversing one
     requires hand-mirroring the control points, and every mirror written by
     hand here has been wrong. One scalar, one easing, both directions. */

  /* Build the band stack. This is a SNAPSHOT, not a clone of live nodes: the
     feed can hold hundreds of rows and deep-cloning it N times on every open
     would cost more than the animation saves. Each band holds one static slab
     carrying the panel's chrome and a text snapshot of the feed, so the slices
     read as the real console while they fly.

     Re-run on every open AND close: the panel is draggable and resizable, so
     both its resting box and its distance from the button move. */
  function miniBuildWarp() {
    const panel = $("mini-console");
    const stack = $("mini-console-warp");
    const W = panel.offsetWidth, H = panel.offsetHeight;
    if (!W || !H) return null;
    // Button hidden: use the centre cached while it was visible, and failing
    // that its CSS spot (right:16 bottom:16, 34x34).
    const centre = miniButtonCentre
      || { x: window.innerWidth - 16 - 17, y: window.innerHeight - 16 - 17 };
    const px = panel.offsetLeft, py = panel.offsetTop;
    // maxDim is the reference's normaliser: the largest distance any point can
    // be from C, so the attenuation reaches exactly 0 at the far corner.
    const maxDim = Math.max(
      Math.hypot(centre.x - px, centre.y - py),
      Math.hypot(centre.x - (px + W), centre.y - (py + H)),
      1);

    // Band count tracks panel height so slices stay ~14px. More bands = smoother
    // shear but more layers; 24 is well past the point of visible difference.
    const N = Math.max(8, Math.min(24, Math.round(H / 14)));
    const bh = H / N;

    // The panel's chrome, read once. Bands must not inherit flex layout -- each
    // slab is an absolutely positioned box of the FULL panel height, offset up
    // by the band's top, so the band reveals exactly its own slice.
    const head = $("mini-console-head");
    const headText = head ? head.innerText.replace(/\s+/g, " ").trim() : "Console";
    const feed = $("mini-console-feed");

    // Measure the real chrome instead of assuming it, so the snapshot the
    // flight shows is the same thing the panel shows on landing. The old
    // hardcoded 18px row was wrong -- the real .log-row is 37px.
    const headH = head ? head.offsetHeight : 33;

    // Reproduce the feed's EXACT visible slice, measured per row rather than
    // counted. The live feed is only pinned to the bottom while new lines are
    // arriving (app.js:2503 runs only when !consoleState.paused), so it can be
    // sitting anywhere -- measured at scrollTop 0 with the oldest line on
    // screen. Two things rule out index arithmetic: the feed is not always at
    // the bottom, and .log-row is NOT a fixed height (long messages wrap, so a
    // row can be 37px or 70px). So each row's real offset and height are read
    // off the live feed and replayed at the same offset.
    const feedRows = [];
    let feedTop = headH;
    if (feed && !miniState.collapsed) {
      // Measured against the panel's own border box, because the stack is
      // positioned there and a 1px border would otherwise offset the whole
      // snapshot by a pixel and let the error accumulate down the rows.
      const fr = feed.getBoundingClientRect();
      const pr = panel.getBoundingClientRect();
      const feedOrigin = fr.top - pr.top;
      feedTop = feedOrigin;
      for (const row of feed.children) {
        const r = row.getBoundingClientRect();
        if (r.bottom <= fr.top - 1 || r.top >= fr.top + feed.clientHeight + 1) continue;
        feedRows.push({
          text: row.innerText.replace(/\s+/g, " ").trim(),
          // Offsets are kept fractional: the live rows carry sub-pixel heights
          // (wrapped text), and rounding here let the rows drift ~3px apart by
          // the bottom of the feed.
          top: r.top - fr.top,
          h: r.height,
        });
      }
    }
    const rowH = feedRows.length ? feedRows[0].h
      : (feed && feed.firstElementChild ? feed.firstElementChild.offsetHeight || 37 : 37);

    stack.style.left = `${px}px`;
    stack.style.top = `${py}px`;
    stack.style.width = `${W}px`;
    stack.style.height = `${H}px`;
    stack.style.setProperty("--twist", WARP_TWIST);
    stack.style.setProperty("--head-h", `${headH}px`);
    stack.style.setProperty("--row-h", `${rowH}px`);
    stack.innerHTML = "";

    const frag = document.createDocumentFragment();
    for (let i = 0; i < N; i++) {
      const band = document.createElement("div");
      band.className = "warp-band";
      const top = i * bh;
      band.style.top = `${top}px`;
      // Neighbouring bands are rotated by different angles -- that is the
      // shear -- so they open a wedge at their shared edge. The overlap is
      // what keeps that wedge closed; 0.5px was too little and the shortfall
      // showed as a hairline. The band's own background (style.css) covers
      // whatever overlap alone cannot.
      band.style.height = `${bh + 1.2}px`;
      // The band's local origin is its own top-left, so the button centre has
      // to be re-expressed relative to that, not to the stack.
      band.style.setProperty("--top", `${top}px`);
      band.style.setProperty("--cx", `${centre.x - px}px`);
      band.style.setProperty("--cy", `${centre.y - (py + top)}px`);
      // This band's centre, and therefore its share of the attenuation.
      const bandCx = px + W / 2, bandCy = py + top + bh / 2;
      const bd = Math.hypot(centre.x - bandCx, centre.y - bandCy) / maxDim;
      band.style.setProperty("--bd", Math.min(1, bd).toFixed(4));

      const slab = document.createElement("div");
      slab.className = "warp-slab";
      slab.style.height = `${H}px`;
      // Header strip, only for the band that contains it.
      if (top <= 4) {
        const bar = document.createElement("div");
        bar.className = "warp-bar";
        bar.textContent = headText;


        slab.appendChild(bar);
      }
      // Feed snapshot. Bottom-anchored, matching the live feed's own
      // scrollTop = scrollHeight: the newest row ends up at the bottom of the
      // panel, so the last frame and the landed panel show the same line in
      // the same place instead of the content jumping.
      if (feedRows.length) {
        const box = document.createElement("div");
        box.className = "warp-feed";
        for (const src of feedRows) {
          const row = document.createElement("div");
          row.className = "warp-row";
          row.textContent = src.text;
          // Replay the live row's own offset and height. Rows are absolutely
          // placed because their heights vary (wrapped messages), so a stacked
          // layout would drift out of step with the panel it replaces.
          row.style.position = "absolute";
          row.style.left = "0";
          row.style.right = "0";
          row.style.top = `${src.top}px`;
          row.style.height = `${src.h}px`;
          box.appendChild(row);
        }
        // bottom:0 with its top under the header, so the box covers exactly the
        // area the real feed covers and the rows land on the same lines.
        box.style.top = `${feedTop}px`;
        slab.appendChild(box);
      }
      band.appendChild(slab);
      frag.appendChild(band);
    }
    stack.appendChild(frag);
    stack.hidden = false;
    return stack;
  }

  /* Drive p from its current value to `to` (1 = open, 0 = closed) and resolve
     when it lands. Only --p is written per frame; the browser re-derives all N
     band transforms from it. Starting from the CURRENT p (not from 0 or 1) is
     what makes a click mid-flight reverse smoothly instead of snapping. */
  function miniWarpTo(to) {
    const stack = $("mini-console-warp");
    if (!stack || stack.hidden) { miniWarping = false; return Promise.resolve(); }
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) {
      stack.style.setProperty("--p", to);
      miniWarping = false;
      return Promise.resolve();
    }
    const from = parseFloat(getComputedStyle(stack).getPropertyValue("--p")) || 0;
    if (miniWarpRAF) cancelAnimationFrame(miniWarpRAF);
    // A new flight supersedes whatever was running. The old promise is settled
    // immediately so its `await` unwinds instead of hanging on a frame loop
    // that will never tick again -- that dangling await was the freeze.
    if (miniWarpSettle) { const s = miniWarpSettle; miniWarpSettle = null; s(); }
    const seq = ++miniWarpSeq;
    miniWarping = true;
    // Keep the stage alive for the whole flight. miniRender() reads
    // miniWarping to decide whether to hide the stage, so it has to be set
    // BEFORE the caller renders -- otherwise a close hides the stage while
    // p is still ~1 and the whole warp animates inside a display:none box.
    miniRender();
    const t0 = performance.now();
    let watchdog = 0;
    return new Promise((res) => {
      // A backgrounded tab gets no animation frames, so the rAF loop below can
      // stall with `await` still pending and strand the console mid-flight.
      // The watchdog finishes the flight on a timer that keeps running when
      // rAF does not; the seq check makes it a no-op once the real loop lands.
      watchdog = setTimeout(() => {
        if (seq !== miniWarpSeq) return;
        stack.style.setProperty("--p", to);
        miniSpinButton(to);
        miniWarpRAF = 0;
        miniWarpSettle = null;
        miniWarping = false;
        res();
      }, WARP_MS + 120);
      miniWarpSettle = res;
      const step = (now) => {
        if (seq !== miniWarpSeq) { clearTimeout(watchdog); return; }
        const t = Math.min(1, (now - t0) / WARP_MS);
        const p = from + (to - from) * warpEase(t);
        stack.style.setProperty("--p", p.toFixed(4));
        miniSpinButton(p);
        if (t < 1) { miniWarpRAF = requestAnimationFrame(step); return; }
        clearTimeout(watchdog);
        miniWarpRAF = 0;
        miniWarpSettle = null;
        miniWarping = false;
        res();
      };
      miniWarpRAF = requestAnimationFrame(step);
    });
  }
  // The reference counter-rotates the trigger through the flight, so the button
  // and the window read as one mechanism.
  function miniSpinButton(p) {
    $("mini-console-show").style.transform = `rotate(${(p * WARP_TWIST).toFixed(2)}deg)`;
  }
  function miniDropWarp() {
    const stack = $("mini-console-warp");
    stack.hidden = true;
    stack.innerHTML = "";
    $("mini-console-show").style.transform = "";
  }

  function warpEase(t) {
    return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
  }

  function miniRender() {
    const panel = $("mini-console"), show = $("mini-console-show");
    // Position FIRST. miniPlace measures the show button to drop the panel
    // beneath it, and miniRender hides that button , so placing afterwards
    // measured a hidden element (a 0x0 rect) and shoved the panel to 8,8.
    if (miniState.open) miniPlace();
    // While p is between 0 and 1 the WARP STACK is what is on screen, not the
    // panel: the panel is the real interactive element and swapping it in
    // mid-flight would pop. miniWarpTo() resolves at p=1 and the open/close
    // handlers swap the two there.
    const stage = $("mini-console-stage");
    const warping = miniWarping;
    if (miniState.open || warping) {
      stage.hidden = false;
      panel.hidden = warping;
      $("mini-console-warp").hidden = !warping;
    } else {
      stage.hidden = true;
      panel.hidden = true;
    }
    // The show button is visible whenever the panel is not: during a close it
    // is warping back INTO it, and mid-flight it counter-rotates with p.
    if (!miniState.open) show.hidden = false;
    $("mini-console-body").hidden = miniState.collapsed;
    // Chevron direction follows state: down = "collapse me", up = "expand me".
    const use = $("mini-console-collapse").querySelector("use");
    use.setAttribute("href", miniState.collapsed ? "#icon-chevron-up" : "#icon-chevron-down");
    const label = miniState.collapsed ? "Expand console" : "Collapse console";
    $("mini-console-collapse").title = label;
    $("mini-console-collapse").setAttribute("aria-label", label);
    miniSave();
  }

  function setupMiniConsole() {
    miniLoad();
    // The open and close flights are the SAME call with a different target, so
    // the close is the exact time-reverse of the open by construction rather
    // than by a second hand-written animation that has to be kept in sync.
    // Neither entry point bails out when a flight is live: a click during the
    // other flight is a legitimate retarget (it reverses from the current p),
    // and dropping it is what left the console stuck open and unclosable.
    async function miniOpen() {
      if (miniState.open && !miniWarping) return;
      miniState.open = true;
      miniPlace();          // sizes + positions the panel
      miniRender();         // button visible for now, so it can be measured
      // Build the stack from the panel's real box, then hand over. The button
      // must still be visible here: miniButtonBox() caches its centre from a
      // layout read, and a display:none button measures 0x0.
      miniBuildWarp();
      $("mini-console-show").hidden = true;
      await miniWarpTo(1);
      // A close pressed during this flight supersedes it; leave the teardown to
      // whichever flight actually landed last.
      if (miniState.open && !miniWarping) {
        miniDropWarp();     // swap the snapshot out for the real panel
        miniRender();
        $("mini-console-input").focus();
      }
      miniSave();
    }
    // The close sequence, shared by the X button and by Escape. Like miniOpen
    // it does NOT bail on miniWarping -- it retargets the live flight to 0.
    async function miniClose() {
      if (!miniState.open && !miniWarping) return;
      miniState.open = false;
      // Build the snapshot BEFORE miniRender(). The stack is measured and
      // populated from the live panel -- offsetWidth, the feed rows, the
      // collapsed state -- and miniRender() hides the panel the moment
      // miniState.open goes false, so calling it first measures a display:none
      // element (0x0), miniBuildWarp() bails, and the close skips its flight
      // entirely. The panel is still on screen here, which is also what the
      // close animates away from.
      miniBuildWarp();
      miniRender();         // reveals the button; the panel is now the snapshot
      await miniWarpTo(0);
      if (!miniState.open && !miniWarping) {
        miniDropWarp();
        $("mini-console-stage").hidden = true;
        $("mini-console").hidden = true;
        miniRender();
      }
      miniSave();
    }
    $("mini-console-show").addEventListener("click", miniOpen);
    $("mini-console-close").addEventListener("click", miniClose);
    // Escape closes it. This replaced "click the dimmed background", which was
    // only possible because the stage was a full-screen pointer-events:auto
    // layer -- and that layer also ate every click meant for the app, so the
    // console could be closed but never used alongside the rest of the UI.
    // The panel is the only clickable part of the stage now, so the stage
    // stays click-through and the camera view underneath keeps working.
    document.addEventListener("keydown", e => {
      if (e.key === "Escape" && miniState.open) miniClose();
    });
    $("mini-console-collapse").addEventListener("click", () => {
      miniState.collapsed = !miniState.collapsed; miniRender();
    });
    $("btn-mini-console-run").addEventListener("click", () =>
      runConsoleCommand($("mini-console-input"), $("mini-console-status")));
    $("mini-console-input").addEventListener("keydown", e => {
      if (e.key === "Enter") {
        e.preventDefault();
        runConsoleCommand($("mini-console-input"), $("mini-console-status"));
      } else if (e.key === "ArrowUp") { e.preventDefault(); recallHistory(1, $("mini-console-input")); }
      else if (e.key === "ArrowDown") { e.preventDefault(); recallHistory(-1, $("mini-console-input")); }
    });

    // Drag by the title bar. Pointer capture, so the drag survives the cursor
    // leaving the bar (and the panel itself).
    const head = $("mini-console-head");
    head.addEventListener("pointerdown", e => {
      if (e.target.closest("button")) return;   // collapse/close are not drags
      const panel = $("mini-console");
      const r = panel.getBoundingClientRect();
      const offX = e.clientX - r.left, offY = e.clientY - r.top;
      head.setPointerCapture(e.pointerId);
      const move = ev => {
        const x = Math.max(0, Math.min(window.innerWidth - 40, ev.clientX - offX));
        const y = Math.max(0, Math.min(window.innerHeight - 34, ev.clientY - offY));
        miniState.pos = { x, y };
        miniPlace();
      };
      const up = () => {
        head.removeEventListener("pointermove", move);
        head.removeEventListener("pointerup", up);
        head.removeEventListener("pointercancel", up);
        miniSave();
      };
      head.addEventListener("pointermove", move);
      head.addEventListener("pointerup", up);
      head.addEventListener("pointercancel", up);
    });

    // Arrow keys nudge, so the panel is reachable without a pointer.
    head.tabIndex = 0;
    head.addEventListener("keydown", e => {
      const step = e.shiftKey ? 40 : 12;
      const p = miniState.pos || { x: window.innerWidth - 500, y: window.innerHeight - 300 };
      if (e.key === "ArrowLeft") miniState.pos = { x: p.x - step, y: p.y };
      else if (e.key === "ArrowRight") miniState.pos = { x: p.x + step, y: p.y };
      else if (e.key === "ArrowUp") miniState.pos = { x: p.x, y: p.y - step };
      else if (e.key === "ArrowDown") miniState.pos = { x: p.x, y: p.y + step };
      else return;
      e.preventDefault();
      miniRender();
    });

    // P19: resize from any of the four corners. Which corner was grabbed decides
    // which corner stays PUT , grabbing the bottom-left moves the left and
    // bottom edges and leaves the top-right anchored, so the panel grows away
    // from the grabbed corner instead of always away from the bottom-right.
    // The single-grip version ignored the grab point entirely, so a
    // bottom-left drag resized the right edge and the panel appeared to jump.
    for (const grip of document.querySelectorAll(".mini-grip")) {
      const corner = grip.dataset.corner;
      const west = corner.includes("w"), north = corner.includes("n");
      grip.addEventListener("pointerdown", (e) => {
        const panel = $("mini-console");
        const r = panel.getBoundingClientRect();
        // The fixed edges: west grips keep the right edge, north grips the bottom.
        const anchorX = west ? r.right : r.left;
        const anchorY = north ? r.bottom : r.top;
        const startX = e.clientX, startY = e.clientY;
        const { maxW, maxH } = miniSize();
        grip.setPointerCapture(e.pointerId);
        grip.classList.add("dragging");
        const move = (ev) => {
          // Width is measured from the anchored edge, so a west grip's delta is
          // negated: dragging left must make the panel WIDER.
          const rawW = (west ? anchorX - ev.clientX : ev.clientX - anchorX);
          const rawH = (north ? anchorY - ev.clientY : ev.clientY - anchorY);
          miniState.size = {
            w: Math.round(Math.min(maxW, Math.max(MINI_MIN_W, rawW))),
            h: Math.round(Math.min(maxH, Math.max(MINI_MIN_H, rawH))),
          };
          miniSizeApply();
          // The fixed corner must not slide, or the panel would crawl as it
          // grows. Re-derive left/top from the anchor on every move.
          const nr = panel.getBoundingClientRect();
          panel.style.left = `${Math.round(west ? anchorX - nr.width : anchorX)}px`;
          panel.style.top = `${Math.round(north ? anchorY - nr.height : anchorY)}px`;
        };
        const up = () => {
          grip.removeEventListener("pointermove", move);
          grip.removeEventListener("pointerup", up);
          grip.removeEventListener("pointercancel", up);
          grip.classList.remove("dragging");
          try { grip.releasePointerCapture(e.pointerId); } catch (err) {}
          miniState.pos = { x: parseFloat(panel.style.left), y: parseFloat(panel.style.top) };
          miniSave();
        };
        grip.addEventListener("pointermove", move);
        grip.addEventListener("pointerup", up);
        grip.addEventListener("pointercancel", up);
        e.preventDefault();
      });
      // Keyboard resize, so every grip is operable without a pointer.
      grip.addEventListener("keydown", (e) => {
        const cur = miniSize();
        const step = e.shiftKey ? 48 : 16;
        const { maxW, maxH } = cur;
        let w = cur.w, h = cur.h;
        if (e.key === "ArrowRight") w += step;
        else if (e.key === "ArrowLeft") w -= step;
        else if (e.key === "ArrowDown") h += step;
        else if (e.key === "ArrowUp") h -= step;
        else return;
        e.preventDefault();
        miniState.size = { w: Math.min(maxW, Math.max(MINI_MIN_W, w)),
                           h: Math.min(maxH, Math.max(MINI_MIN_H, h)) };
        miniSizeApply();
        miniSave();
      });
    }

    // A window resize moves the button and re-clamps the panel, so the warp's
    // aim is stale. miniPlace() can clamp the panel to a different spot, so
    // re-place after it. Nothing to re-aim: the stack is rebuilt from the live
    // box on every open and close, and there is no persistent vector to keep.
    window.addEventListener("resize", () => {
      if (miniState.open) miniPlace();
    });
    miniDropWarp();
    miniRender();
    // A panel restored from localStorage is deliberately NOT animated. There is
    // nothing to erupt out of -- the button was never pressed this session, so
    // it is display:none and the warp would have no origin. miniRender() above
    // has already made the real panel visible, which is what a reload should
    // look like. The stack is dropped first so a half-finished flight can never
    // come back from localStorage as a frozen overlay.
  }

  // ── P5: video transport ────────────────────────────────────
  // The transport mirrors real source state. It never infers "paused" from a
  // missing frame , video_paused comes from the state payload, so a live camera
  // is never mistaken for a paused clip and vice versa.
  function setTransportIcon(id) {
    const btn = $("btn-video-toggle"), use = btn.querySelector("use");
    const paused = lastSource && lastSource.video_paused;
    use.setAttribute("href", paused ? "#icon-play" : "#icon-pause");
    const label = paused ? "Resume" : "Pause";
    btn.title = label; btn.setAttribute("aria-label", label);
  }

  function renderTransport(source) {
    lastSource = source || {};
    const isVideo = lastSource.type === "video";
    // P24: the status line no longer repeats the bar. It used to read
    // "Paused · test.mkv" / "test.mkv · frame N", and every part of that is
    // already on the bar , the pause button says Pause/Resume, and
    // #transport-position carries the frame counter , which is what made the bar
    // wrap to two rows. It now carries only what the bar does NOT show: which
    // SOURCE is loaded, and whether the stream has no signal at all. That is the
    // information you need precisely when the bar looks normal and nothing is
    // moving.
    const name = (lastSource.path || "").split("/").pop();
    $("transport-status").textContent =
      lastSource.type === "live" ? "Live camera"
      : isVideo ? (name || "recording")
      : "No source";
    // P14: position readout. Kept separate so it stays a short label.
    const total = lastSource.total_frames || 0;
    const pos = $("transport-position");
    if (isVideo && total) {
      const frame = lastSource.frame || 0;
      const dur = Number(lastSource.duration) || 0;
      const elapsed = dur ? (frame / total) * dur : 0;
      const secs = (v) => `${Math.floor(v / 60)}:${String(Math.floor(v % 60)).padStart(2, "0")}`;
      pos.textContent = `${frame} / ${total} · ${secs(elapsed)}`;
    } else {
      pos.textContent = "n/a";
    }
    // The rate is a property of the clip, so reflect the server's value rather
    // than assuming 1x: a reload mid-clip at 2x must not show 1x.
    const speed = $("video-speed");
    if (isVideo && speed && lastSource.speed != null) {
      const v = String(lastSource.speed);
      if ([...speed.options].some(o => o.value === v)) speed.value = v;
    }
    if (speed) speed.disabled = !isVideo;
    for (const id of ["btn-video-toggle", "btn-video-restart"])
      if ($(id)) $(id).disabled = !isVideo;
    setTransportIcon();
  }

  // Load opens a native file dialog (on the server, like the other pickers) so
  // any recording can be chosen from anywhere. It reopens in the folder of the
  // last one loaded, else in the Recording pane's folder.
  const VIDEO_DIR_KEY = "maldi.videoDir";
  $("btn-load-video").addEventListener("click", async () => {
    let start = "";
    try { start = localStorage.getItem(VIDEO_DIR_KEY) || ""; } catch (e) { /* none */ }
    if (!start) start = $("rec-dir")?.value.trim() || "";
    let path = "";
    try { path = (await api("POST", "/api/pick-video", { start })).path; }
    catch (e) {
      toast(e.message, "err");
      path = window.prompt("Recording (full path):", start ? start + "/" : "") || "";
    }
    if (!path) return;
    try {
      await api("POST", `/api/camera/start?filepath=${encodeURIComponent(path)}`);
      toast(`Loaded ${path.split(/[\\/]/).pop()}`, "ok");
      try { localStorage.setItem(VIDEO_DIR_KEY, path.replace(/[\\/][^\\/]*$/, "")); } catch (e) { /* per-viewer */ }
    } catch (e) { toast(`Load video: ${e.message}`, "err"); }
  });

  $("btn-video-toggle").addEventListener("click", async () => {
    if (!(lastSource && lastSource.type === "video")) return;
    const route = lastSource.video_paused ? "/api/video/resume" : "/api/video/pause";
    try { await api("POST", route); }
    catch (e) { toast(`Transport: ${e.message}`, "err"); }
  });

  $("btn-video-restart").addEventListener("click", async () => {
    try { await api("POST", "/api/video/restart"); toast("Clip restarted", "ok"); }
    catch (e) { toast(`Restart: ${e.message}`, "err"); }
  });

  // P14 playback rate. Sent to the server, which owns the pacer; the local
  // select is only a request. On failure it is put back to the value the server
  // last reported, so the control never claims a rate that isn't running.
  $("video-speed")?.addEventListener("change", async (e) => {
    const sel = e.target, want = Number(sel.value);
    try {
      const r = await api("POST", "/api/video/speed", { rate: want });
      if (r.rate != null && String(r.rate) !== sel.value) sel.value = String(r.rate);
    } catch (err) {
      toast(`Speed: ${err.message}`, "err");
      const back = lastSource && lastSource.speed != null ? String(lastSource.speed) : "1";
      if ([...sel.options].some(o => o.value === back)) sel.value = back;
    }
  });

  $("btn-camera-live").addEventListener("click", async () => {
    try { await api("POST", "/api/camera/live"); toast("Live camera requested", "ok"); }
    catch (e) { toast(`Camera: ${e.message}`, "err"); }
  });

  /* P19: the camera bar. The overlay controls ARE the controls now , they were
     moved out of the Camera pane, ids and all, so there is one implementation
     rather than a bar delegating to a pane copy that could rot. What is left
     here is the bar's own behaviour: hover reveal and fullscreen. */
  function setupCamBar() {
    const container = $("stream-container");
    const bar = $("cam-bar");
    /* Reveal on hover near the BOTTOM of the camera, like YouTube: the pointer
       has to be in the lower band, not anywhere over the image, or the bar
       flickers whenever the cursor crosses the frame. It also reveals on
       focus-within (CSS) so the controls are keyboard-reachable. */
    const band = () => Math.max(80, Math.round(container.getBoundingClientRect().height * 0.28));
    const show = () => container.classList.add("cam-bar-hover");
    const hide = (e) => {
      // Don't hide while the pointer is still over the bar itself, or moving
      // onto a control makes it vanish under the cursor.
      if (bar.contains(e.relatedTarget)) return;
      container.classList.remove("cam-bar-hover");
    };
    container.addEventListener("mousemove", (e) => {
      const r = container.getBoundingClientRect();
      if (e.clientY >= r.bottom - band()) show(); else hide(e);
    });
    container.addEventListener("mouseleave", hide);
    bar.addEventListener("mouseenter", show);

    // Fullscreen on the stream container only.
    const fsBtn = $("btn-cam-fullscreen");
    const setFsIcon = () => {
      const on = document.fullscreenElement === container;
      fsBtn.querySelector("use").setAttribute("href", on ? "#icon-fullscreen-exit" : "#icon-fullscreen");
      fsBtn.title = on ? "Exit fullscreen" : "Fullscreen";
      fsBtn.setAttribute("aria-label", fsBtn.title);
      // The container's size changes wholesale in fullscreen, so the overlay
      // canvas and image must be re-measured or the gate overlay desyncs.
      if (on) { syncCanvasSize(); redrawCanvas(); }
    };
    fsBtn.addEventListener("click", async () => {
      try {
        if (document.fullscreenElement === container) await document.exitFullscreen();
        else await container.requestFullscreen();
      } catch (e) { toast(`Fullscreen: ${e.message}`, "err"); }
    });
    document.addEventListener("fullscreenchange", () => { setFsIcon(); syncCanvasSize(); });
  }

  $("btn-restart-all").addEventListener("click", async () => {
    try {
      const r = await api("POST", "/api/system/apply-config", {});
      toast(`Devices restarted , camera: ${r.source}, pumps: ${r.pumps}, stage: ${r.stage}`, "ok");
      refreshPumpRanges();
    } catch (e) { toast(`Restart: ${e.message}`, "err"); }
  });

  // Defer MJPEG src to after load: an endless multipart stream never fires
  // the window load event, which breaks automated browsers waiting on load.
  window.addEventListener("load", () => {
    $("stream").src = "/stream.mjpeg";
    loadFilters();
  });
  // A broken stream retries on its own rather than leaving a frozen picture.
  $("stream").addEventListener("error", () => {
    clearTimeout(reattachStream.retry);
    reattachStream.retry = setTimeout(reattachStream, 1500);
  });
  $("stream").addEventListener("load", () => { syncCanvasSize(); redrawCanvas(); });

  // ── v3: zoom/pan, gate-bar drag, keyboard jog, hist line drag, buttons ──
  let panDrag = null, zoom = 1, panX = 0, panY = 0;

  function distToSeg(px, py, x1, y1, x2, y2) {
    const dx = x2 - x1, dy = y2 - y1;
    const l2 = dx * dx + dy * dy || 1;
    const t = Math.max(0, Math.min(1, ((px - x1) * dx + (py - y1) * dy) / l2));
    return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
  }

  function hitGate(x, y) {
    if (!frameKnown()) return null;
    const [imageX, imageY] = viewportToImage(x, y);
    const d = streamDims();
    const { W, H } = viewSize();
    const dx = W / d.w, dy = H / d.h;
    for (const t of trackersCache) {
      // Arrays have two gates; only the line gate is draggable, so arrays are
      // picked up by the "Redraw Gates" buttons rather than by dragging.
      if (t.type === "array" || t.type === "square" || !t.gates || !t.gates.length) continue;
      const g = t.gates[0];
      if (distToSeg(imageX, imageY, g.point_a[0] * dx, g.point_a[1] * dy,
                    g.point_b[0] * dx, g.point_b[1] * dy) < 8 / zoom)
        return { t, y0: y, paY: g.point_a[1], pbY: g.point_b[1] };
    }
    return null;
  }

  function applyZoomTransform() {
    const r = canvas.getBoundingClientRect();
    const size = viewSize();
    const vw = r.width || size.W, vh = r.height || size.H;
    const iw = r.width || size.W, ih = r.height || size.H;
    const p = geometry.clampPan(panX, panY, zoom, vw, vh, iw, ih);
    panX = p.x; panY = p.y;
    // Translate in viewport pixels before scaling: CSS transforms apply
    // right-to-left, and pan is stored in untransformed image pixels.
    $("zoomer").style.transform = `translate(${panX * zoom}px, ${panY * zoom}px) scale(${zoom})`;
  }
  function startPan(e) {
    if (zoom <= 1 || !setInteractionState(ISTATE.PAN)) return;
    panDrag = { x: e.clientX, y: e.clientY, px: panX, py: panY };
  }
  // Ctrl-pan while a gate draw is armed. Deliberately does NOT go through
  // setInteractionState: the state machine only allows a draw to move to IDLE,
  // so requesting PAN from GATE_DRAW is refused and the override silently did
  // nothing. Panning is a transient pointer gesture, not a mode , the armed
  // draw must survive it, which is the whole point of the override.
  function startPanOverride(e) {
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
    const rect = $("stream-container").getBoundingClientRect();
    const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
    const point = geometry.zoomAtPoint(zoom, nz, panX, panY, sx, sy);
    zoom = point.zoom; panX = point.panX; panY = point.panY;
    applyZoomTransform();
  }, { passive: false });
  $("stream-container").addEventListener("dblclick", () => {
    zoom = 1; panX = panY = 0; applyZoomTransform(); redrawCanvas();
  });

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
    const stagePane = document.querySelector('.mini-pane[data-pane="stage"]');
    const stageActive = stagePane?.classList.contains("active");
    if (document.activeElement !== $("stream-container") && !stageActive) return;
    if (["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName) || e.target.isContentEditable) return;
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
  function histogramValueAt(clientX) {
    const r = els.histCanvas.getBoundingClientRect();
    // Fraction across the element, straight to a 0..255 bin. Expressing it as a
    // fraction (rather than via the backing store) makes it dpr-independent for
    // free , the old form cancelled out but read as if it did not.
    return Math.max(0, Math.min(255, Math.round((clientX - r.left) / r.width * 255)));
  }
  // P24: the Histogram Mask card is now the ONLY place hist_min/hist_max live.
  // The duplicate spin boxes and the "Apply Range Mask" checkbox that used to sit
  // under the plot are gone , that checkbox was the same as the card's own enable
  // box, and two controls writing one filter is how they end up disagreeing.
  // Values are resolved fresh each time because the card is re-rendered whenever
  // server state changes, so a cached number would go stale.
  // P24: the canvas is created here rather than lazily on first mount, because the
  // drag listeners below bind to `els.histCanvas` immediately. It stays detached
  // until renderFilters() puts it in the card.
  createHistogramCanvas();
  const HIST_LIVE_APPLY_MS = 60;
  let histLiveAt = 0, histLiveTimer = null;

  // Found by data attributes, not a fixed id: the card is rebuilt on every render.
  // The enable checkbox is `.fc-enable` (it marks the whole filter on/off, so it
  // carries no data-p); the parameter inputs all do.
  const histCardInput = (param) =>
    document.querySelector(`#filter-cards input[data-f="histogram_mask"][data-p="${param}"]`);
  const histCardEnabled = () =>
    document.querySelector('#filter-cards .filter-card[data-name="histogram_mask"] .fc-enable');
  function histRange() {
    const lo = histCardInput("hist_min"), hi = histCardInput("hist_max");
    return { min: lo ? +lo.value : 0, max: hi ? +hi.value : 255, lo, hi };
  }
  function applyHistogramRangeNow() {
    histLiveAt = performance.now();
    const { min, max } = histRange();
    const on = histCardEnabled();
    applyFilterDirect("histogram_mask", on ? on.checked : false,
      { hist_min: min, hist_max: max });
  }
  function scheduleHistogramRangeApply() {
    const wait = HIST_LIVE_APPLY_MS - (performance.now() - histLiveAt);
    if (wait <= 0) { applyHistogramRangeNow(); return; }
    if (histLiveTimer) return;           // a trailing apply is already queued
    histLiveTimer = setTimeout(() => { histLiveTimer = null; applyHistogramRangeNow(); }, wait);
  }
  function flushHistogramRange() {
    if (histLiveTimer) { clearTimeout(histLiveTimer); histLiveTimer = null; }
    applyHistogramRangeNow();
  }
  els.histCanvas.addEventListener("pointerdown", e => {
    const x = histogramValueAt(e.clientX);
    const { min, max } = histRange();
    histDrag = Math.abs(x - min) < 7 ? "min" : Math.abs(x - max) < 7 ? "max" : null;
    if (histDrag) els.histCanvas.setPointerCapture(e.pointerId);
  });
  els.histCanvas.addEventListener("pointermove", e => {
    if (!histDrag) return;
    const v = histogramValueAt(e.clientX);
    // Re-resolved every move, not captured in pointerdown: the card is rebuilt
    // with innerHTML whenever filter state comes back from the server, which
    // replaces the input elements. A captured reference would then be detached
    // and the drag would silently stop writing.
    const { lo, hi } = histRange();
    if (!lo || !hi) return;
    // Writing into the card's own inputs keeps the number the operator sees and
    // the number the filter uses identical by construction.
    if (histDrag === "min") lo.value = Math.min(v, +hi.value - 1);
    else hi.value = Math.max(v, +lo.value + 1);
    scheduleHistogramRangeApply();       // live, throttled
  });
  els.histCanvas.addEventListener("pointerup", () => { if (histDrag) flushHistogramRange(); histDrag = null; });
  els.histCanvas.addEventListener("pointercancel", () => { histDrag = null; });

  // P24: the card's Min/Max inputs are already wired by the per-param `change`
  // binding in renderFilterCards, so they need no listeners here.
  // P20: the frame-diff spin boxes moved onto the frame_diff filter card, where
  // the existing per-param `change` binding picks them up.

  // buttons: bit depth, restart camera
  // P24: the stream bar's "Refresh Devices" button was removed. It POSTed
  // /api/devices/refresh, which is exactly what btn-restart-all already does,
  // so the two buttons were the same action under two labels. The endpoint
  // stays (restart-all calls the same re-detection path server-side).
  async function refreshCameraControlsAfterRestart() {
    /* The restart returns as soon as the new thread is created; the camera is
       still opening, so an immediate read would report the state of a camera
       that is not up yet and the controls would flash stale values. Poll until
       the device is streaming, then take the server's numbers (ms, percent) as
       the truth. This is the path that used to leave the sliders showing the
       pre-restart values while the camera ran at the post-restart ones. */
    for (let i = 0; i < 20; i++) {
      await new Promise(r => setTimeout(r, 250));
      try {
        const d = await api("GET", "/api/camera/info");
        await loadCameraInfo();
        if (d.device === "streaming") return;
      } catch (e) { /* not up yet; keep waiting */ }
    }
  }

  /* Bit depth is a RESTART-scoped setting, not a live one: the camera has to be
     reopened with the right pixel format, which is why this goes to
     /api/camera/settings rather than the per-param live path. The server
     rescale thresholds to the new scale and restarts the camera, so the reply
     says which happened and the message reflects it , "applied" alone would be
     a lie, because the live set_settings could never have taken effect. */
  $("btn-bd-apply").addEventListener("click", async () => {
    try {
      const depth = +$("cam-bitdepth").value;
      const r = await api("POST", "/api/camera/settings", { bit_depth: depth });
      if (r.restarted) {
        toast(`Bit depth ${depth}-bit , camera reopened` +
              (r.rescaled ? ", thresholds rescaled to the new range" : ""), "ok");
        // The camera is briefly absent while it reopens, and the filter cards
        // and plots now describe a different scale, so both are refetched.
        loadFilters();
        loadTrackers();
        await refreshCameraControlsAfterRestart();
      } else {
        toast(`Bit depth ${depth}-bit applied`, "ok");
      }
    } catch (e) { toast(`Bit depth: ${e.message}`, "err"); }
  });
  $("btn-restart-camera").addEventListener("click", async () => {
    try {
      const r = await api("POST", "/api/system/restart-camera");
      toast(`Camera source: ${r.source}`, "ok");
      await refreshCameraControlsAfterRestart();
    } catch (e) { toast(`Restart: ${e.message}`, "err"); }
  });

  // collapsible sections: wrap each mini-pane fieldset in <details>
  // Every section starts closed; the operator opens what they need, and that
  // is remembered for the browser session (sessionStorage), keyed by pane and
  // title so a tab switch or reload keeps them as left.
  const SECTION_KEY = "maldi.sections";
  const sectionsOpen = (() => {
    try { return JSON.parse(sessionStorage.getItem(SECTION_KEY) || "{}") || {}; }
    catch (e) { return {}; }
  })();
  document.querySelectorAll(".mini-pane fieldset.groupbox").forEach(fs => {
    const d = document.createElement("details");
    d.className = "collapsible";
    const legend = fs.querySelector("legend");
    const sectionKey = `${fs.closest(".mini-pane")?.dataset.pane || ""}/${legend ? legend.textContent.trim() : "Section"}`;
    d.open = sectionsOpen[sectionKey] === true;
    d.addEventListener("toggle", () => {
      sectionsOpen[sectionKey] = d.open;
      try { sessionStorage.setItem(SECTION_KEY, JSON.stringify(sectionsOpen)); } catch (e) { /* per-session convenience */ }
    });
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

  // P12: a settings dialog sends only the fragment it owns (one filter, one
  // axis), so POST /api/config has to MERGE into the saved config rather than
  // replace it , otherwise saving one filter would wipe the others' entries.
  function deepMerge(target, patch) {
    for (const [k, v] of Object.entries(patch || {})) {
      if (v === undefined) continue;
      if (v && typeof v === "object" && !Array.isArray(v))
        target[k] = deepMerge(target[k] && typeof target[k] === "object" ? target[k] : {}, v);
      else target[k] = v;
    }
    return target;
  }

  // ── P10: per-pane settings ────────────────────────────────
  // One gear per pane, placed in that pane's first section header (the summary
  // the collapsible wrapper above just built) or in its existing pane header.
  // Clicking it opens the shared dialog; pane_settings.js owns the contents.
  const PANE_GEARS = ["camera", "trackers", "stage", "recording"];
  PANE_GEARS.forEach((name) => {
    const pane = document.querySelector(`.mini-pane[data-pane="${name}"]`);
    if (!pane) return;
    const anchor = pane.querySelector(".pane-header, details.collapsible > summary");
    if (!anchor) return;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn-icon pane-gear";
    btn.dataset.pane = name;
    btn.title = `${name[0].toUpperCase()}${name.slice(1)} settings`;
    btn.setAttribute("aria-label", btn.title);
    btn.innerHTML = '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><use href="#icon-gear"/></svg>';
    // A click inside a <summary> toggles the section, so the gear has to
    // swallow the event or every settings click also collapses the pane.
    btn.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); });
    anchor.appendChild(btn);
  });
  // Sections that need their OWN gear rather than their pane's. They cannot go
  // in the <legend>: the collapsible wrapper above strips the legend and moves
  // its text into a <summary>, so anything inside it is deleted on boot. Match
  // the summary by its title text instead.
  [["Filter Order", "filterorder"], ["Histogram", "histogram"]].forEach(([title, pane]) => {
    const summary = [...document.querySelectorAll("details.collapsible > summary")]
      .find((s) => s.textContent.trim().startsWith(title));
    if (!summary) return;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn-icon pane-gear section-gear";
    btn.dataset.pane = pane;
    btn.title = `${title} settings`;
    btn.setAttribute("aria-label", btn.title);
    btn.innerHTML = '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><use href="#icon-gear"/></svg>';
    btn.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); });
    summary.appendChild(btn);
  });
  // ── One-Offs: LHS Spontaneous Characterization ─────────────
  // The corridor is entered as 4 rows of (P_w, P_o low, P_o high) -- 8
  // vertices -- and the server fills it with N Latin Hypercube points
  // (app/oneoffs/lhs_spontaneous.py). The run itself lives on the server, so
  // this panel only edits the plan and polls GET /api/oneoffs/lhs/status; a
  // page reload mid-run re-attaches to it instead of losing it.
  // `points` is the run list: the first `nv` are the 8 corridor vertices (recorded
  // first), then the sample.
  const lhs = { polygon: null, points: [], seed: null, cov: null, design: "cvt", boundary: true, n: 0, nv: 0,
                done: new Set(), current: null, running: false, phase: "idle" };
  const lhsInputs = () => [...document.querySelectorAll("#lhs-box .lhs-v")];

  function lhsRows() {
    const rows = [0, 1, 2, 3].map(() => ({}));
    let ok = true;
    for (const el of lhsInputs()) {
      const v = el.value.trim() === "" ? NaN : Number(el.value);
      el.classList.toggle("invalid", el.value.trim() !== "" && !Number.isFinite(v));
      if (!Number.isFinite(v)) ok = false;
      rows[+el.dataset.row][el.dataset.key] = v;
    }
    return ok ? rows : null;
  }

  function lhsSetRows(rows) {
    for (const el of lhsInputs()) {
      const r = rows[+el.dataset.row];
      el.value = r && r[el.dataset.key] != null ? r[el.dataset.key] : "";
    }
  }

  function lhsUpdateButtons() {
    const rowsOk = !!lhsRows();
    $("btn-lhs-generate").disabled = lhs.running || !rowsOk;
    // The tracker is optional: with none selected the run only records.
    $("btn-lhs-record").disabled = lhs.running || !lhs.points.length
      || !$("lhs-dir").value.trim();
    $("btn-lhs-stop").disabled = !lhs.running;
    $("btn-lhs-save").disabled = lhs.running || !lhs.points.length;
    // The boundary option only exists for the space-filling design.
    $("lhs-boundary").disabled = lhs.running || $("lhs-design").value !== "cvt";
    // Nothing that defines the run may change while it is being recorded.
    for (const el of [...lhsInputs(), $("lhs-n"), $("lhs-seed"), $("lhs-design"), $("lhs-water"), $("lhs-oil"),
                      $("lhs-tracker"), $("lhs-dir"), $("btn-lhs-dir"), $("lhs-duration"),
                      $("lhs-settle"), $("lhs-fps"), $("btn-lhs-load")]) {
      if (el) el.disabled = lhs.running;
    }
  }

  function lhsInfo() {
    if (!lhs.points.length) { $("lhs-gen-info").textContent = ""; return; }
    // Spacing min / mean and the largest gap. The mean alone flatters a
    // clumped design (clumps shorten it), so the gap is the coverage figure.
    const c = lhs.cov || {};
    const f = (v) => (v == null ? "?" : Number(v).toFixed(1));
    const cov = c.nn_mean_mbar != null
      ? ` · spacing min ${f(c.nn_min_mbar)} / mean ${f(c.nn_mean_mbar)} · largest gap ${f(c.gap_max_mbar)} mBar` : "";
    const design = lhs.design === "cvt" ? (lhs.boundary ? "CVT + boundary" : "CVT") : "LHS";
    const split = lhs.nv ? `${lhs.nv} vertices first, then ${lhs.points.length - lhs.nv} ${design}`
                         : design;
    $("lhs-gen-info").textContent =
      `${lhs.points.length} points (${split})${cov} · seed ${lhs.seed ?? "?"} · ${lhs.done.size} recorded`;
  }

  // Round numbers for axis ticks: 1, 2 or 5 x 10^k.
  function niceStep(span, target) {
    const raw = span / Math.max(1, target);
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const f = raw / mag;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * mag;
  }

  function lhsDraw() {
    const cv = $("lhs-plot");
    if (!cv) return;
    const dpr = window.devicePixelRatio || 1;
    const cssW = cv.clientWidth || 380, cssH = cv.clientHeight || 300;
    if (cv.width !== Math.round(cssW * dpr) || cv.height !== Math.round(cssH * dpr)) {
      cv.width = Math.round(cssW * dpr); cv.height = Math.round(cssH * dpr);
    }
    const ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);
    const L = 46, R = 10, T = 10, B = 34;
    const pw = cssW - L - R, ph = cssH - T - B;
    // The vertices being typed are drawn live, before Generate, so a typo is
    // visible as a broken outline rather than as a 400 from the server.
    const rows = lhsRows();
    const poly = lhs.polygon || (rows ? [...rows].sort((a, b) => a.P_w - b.P_w)
      .map(r => [r.P_w, r.P_o_low]).concat([...rows].sort((a, b) => b.P_w - a.P_w)
      .map(r => [r.P_w, r.P_o_high])) : null);
    const all = [...(poly || []), ...lhs.points];
    ctx.font = "10px monospace";
    if (!all.length) {
      ctx.fillStyle = "#777";
      ctx.fillText("Enter the 8 vertices to see the corridor", L, T + ph / 2);
      return;
    }
    let x0 = Math.min(...all.map(p => p[0])), x1 = Math.max(...all.map(p => p[0]));
    let y0 = Math.min(...all.map(p => p[1])), y1 = Math.max(...all.map(p => p[1]));
    const padX = (x1 - x0 || 10) * 0.06, padY = (y1 - y0 || 10) * 0.06;
    x0 -= padX; x1 += padX; y0 -= padY; y1 += padY;
    const X = v => L + ((v - x0) / (x1 - x0)) * pw;
    const Y = v => T + ph - ((v - y0) / (y1 - y0)) * ph;
    // grid + ticks
    ctx.strokeStyle = "#262626"; ctx.fillStyle = "#999"; ctx.lineWidth = 1;
    const sx = niceStep(x1 - x0, 5), sy = niceStep(y1 - y0, 5);
    ctx.textAlign = "center";
    for (let v = Math.ceil(x0 / sx) * sx; v <= x1; v += sx) {
      ctx.beginPath(); ctx.moveTo(X(v), T); ctx.lineTo(X(v), T + ph); ctx.stroke();
      ctx.fillText(+v.toFixed(6), X(v), T + ph + 12);
    }
    ctx.textAlign = "right";
    for (let v = Math.ceil(y0 / sy) * sy; v <= y1; v += sy) {
      ctx.beginPath(); ctx.moveTo(L, Y(v)); ctx.lineTo(L + pw, Y(v)); ctx.stroke();
      ctx.fillText(+v.toFixed(6), L - 4, Y(v) + 3);
    }
    ctx.strokeStyle = "#555"; ctx.strokeRect(L, T, pw, ph);
    ctx.fillStyle = "#bbb"; ctx.textAlign = "center";
    ctx.fillText("P_water (mBar)", L + pw / 2, cssH - 6);
    ctx.save(); ctx.translate(11, T + ph / 2); ctx.rotate(-Math.PI / 2);
    ctx.fillText("P_oil (mBar)", 0, 0); ctx.restore();
    ctx.textAlign = "left";
    // corridor outline
    if (poly) {
      ctx.strokeStyle = "rgba(61,139,255,.7)"; ctx.fillStyle = "rgba(61,139,255,.08)";
      ctx.beginPath();
      poly.forEach((p, k) => (k ? ctx.lineTo(X(p[0]), Y(p[1])) : ctx.moveTo(X(p[0]), Y(p[1]))));
      ctx.closePath(); ctx.fill(); ctx.stroke();
    }
    // LHS points: red pending, green recorded
    const r = lhs.points.length > 2000 ? 1.4 : lhs.points.length > 400 ? 2 : 3;
    lhs.points.forEach((p, i) => {
      if (i < lhs.nv) return;                  // vertices are drawn below
      ctx.fillStyle = lhs.done.has(i) ? "#20e020" : "#e03030";
      ctx.beginPath(); ctx.arc(X(p[0]), Y(p[1]), r, 0, Math.PI * 2); ctx.fill();
    });
    // The vertices are run points too (recorded first): blue until recorded,
    // then green with a blue ring so they stay distinguishable on the outline.
    if (lhs.nv) {
      for (let i = 0; i < lhs.nv; i++) {
        const p = lhs.points[i], done = lhs.done.has(i);
        ctx.beginPath(); ctx.arc(X(p[0]), Y(p[1]), 4.5, 0, Math.PI * 2);
        ctx.fillStyle = done ? "#20e020" : "#3d8bff"; ctx.fill();
        if (done) { ctx.strokeStyle = "#3d8bff"; ctx.lineWidth = 2; ctx.stroke(); ctx.lineWidth = 1; }
      }
    } else if (poly) {                         // before Generate, and old configs
      ctx.fillStyle = "#3d8bff";
      for (const p of poly) { ctx.beginPath(); ctx.arc(X(p[0]), Y(p[1]), 4, 0, Math.PI * 2); ctx.fill(); }
    }
    // the point being recorded
    if (lhs.current != null && lhs.points[lhs.current]) {
      const p = lhs.points[lhs.current];
      ctx.strokeStyle = "#ffb000"; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.arc(X(p[0]), Y(p[1]), 6, 0, Math.PI * 2); ctx.stroke();
      ctx.lineWidth = 1;
    }
  }

  function lhsClearPoints() {
    lhs.polygon = null; lhs.points = []; lhs.seed = null; lhs.cov = null; lhs.nv = 0; lhs.n = 0;
    lhs.done = new Set(); lhs.current = null;
  }

  // The tracker select lists ARRAY trackers only: the run statistics (size,
  // speed, frequency) come from the array's droplet pairs. "None" records
  // without measuring. The first array is preselected until the operator
  // chooses, so a forgotten selection is not a silent run without statistics.
  function lhsRefreshTrackers() {
    const sel = $("lhs-tracker");
    if (!sel) return;
    const keep = sel.value;
    const arrays = trackersCache.filter(t => t.type === "array");
    sel.innerHTML = `<option value="">None (record only)</option>` +
      arrays.map(t => `<option value="${t.name}">${t.name}</option>`).join("");
    if (arrays.some(t => t.name === keep)) sel.value = keep;
    else if (!sel.dataset.chosen && arrays.length) sel.value = arrays[0].name;
    lhsUpdateButtons();
  }

  async function lhsApplyConfig(cfg) {
    // The server re-created the run's tracker (trackers do not survive a
    // restart); list it before selecting it.
    if (cfg.tracker_restored) await loadTrackers();
    lhsSetRows(cfg.rows || []);
    lhs.polygon = cfg.polygon;
    lhs.points = (cfg.points || []).map(p => [p.P_w, p.P_o]);
    // Vertices lead the list; configs from before they were recorded have none.
    lhs.nv = (cfg.points || []).filter(p => p.kind === "vertex").length;
    lhs.n = cfg.lhs?.n ?? (lhs.points.length - lhs.nv);
    lhs.done = new Set((cfg.points || []).filter(p => p.done).map(p => p.i));
    lhs.seed = cfg.lhs?.seed ?? null; lhs.cov = cfg.lhs || null;
    lhs.design = cfg.lhs?.design || "lhs";      // configs older than CVT were LHS
    lhs.boundary = !!cfg.lhs?.boundary;          // ...and older than this, CVT had none
    $("lhs-design").value = lhs.design;
    $("lhs-boundary").checked = lhs.design !== "cvt" || lhs.boundary;
    $("lhs-n").value = lhs.n;
    $("lhs-seed").value = lhs.seed ?? "";
    $("lhs-dir").value = cfg.root || "";
    if (cfg.pumps) {
      $("lhs-water").value = cfg.pumps.water_channel;
      $("lhs-oil").value = cfg.pumps.oil_channel;
    }
    if (cfg.record) {
      $("lhs-duration").value = cfg.record.duration_s;
      $("lhs-settle").value = cfg.record.settle_s;
      $("lhs-fps").value = cfg.record.fps;
    }
    const tname = cfg.tracker?.name;
    $("lhs-tracker").dataset.chosen = "1";
    if (tname && [...$("lhs-tracker").options].some(o => o.value === tname)) $("lhs-tracker").value = tname;
    else if (tname) { $("lhs-tracker").value = ""; toast(`Tracker "${tname}" from the config does not exist; recording without one`, "err"); }
    else $("lhs-tracker").value = "";          // the run had no tracker
    lhsInfo(); lhsDraw(); lhsUpdateButtons();
  }

  function lhsShowStatus(s) {
    const el = $("lhs-status");
    const where = s.current
      ? ` · ${s.current.kind === "vertex" ? "vertex " : ""}P_w ${s.current.P_w}, P_o ${s.current.P_o}` : "";
    const left = s.remaining_s != null ? ` · ${Number(s.remaining_s).toFixed(1)} s` : "";
    if (s.running) {
      setMsg(el, `Point ${Math.min(s.done_count + 1, s.total)}/${s.total} · ${s.phase}${left}${where}`, "ok");
    } else if (s.phase === "error") {
      setMsg(el, `Stopped on error: ${s.error}`, "err");
    } else if (s.phase === "done") {
      setMsg(el, `Done: ${s.done_count}/${s.total} recorded`, "ok");
    } else if (s.phase === "stopped") {
      setMsg(el, `Stopped: ${s.done_count}/${s.total} recorded. Record resumes.`, "");
    }
  }

  let lhsAttaching = false;
  async function lhsPoll() {
    const paneActive = document.querySelector('.mini-pane[data-pane="oneoffs"]')?.classList.contains("active");
    if (!lhs.running && !paneActive) return;
    let s;
    try { s = await api("GET", "/api/oneoffs/lhs/status"); } catch (e) { return; }
    const wasRunning = lhs.running;
    lhs.running = s.running; lhs.phase = s.phase;
    // A reload mid-run: fetch the plan the server is executing.
    if (s.running && s.root && !lhs.points.length && !lhsAttaching) {
      lhsAttaching = true;
      try { await lhsApplyConfig(await api("POST", "/api/oneoffs/lhs/load", { path: s.root })); }
      catch (e) {} finally { lhsAttaching = false; }
    }
    if (s.root && s.root === $("lhs-dir").value.trim() && s.total === lhs.points.length) {
      lhs.done = new Set(s.done);
      lhs.current = s.running ? s.index : null;
    }
    if (s.running || wasRunning) lhsShowStatus(s);
    if (wasRunning && !s.running) toast(`Characterization run ${s.phase}`, s.phase === "error" ? "err" : "ok");
    lhsInfo(); lhsDraw(); lhsUpdateButtons();
  }

  async function lhsInit() {
    if (!$("lhs-box")) return;
    let n = 2;
    try { n = (await api("GET", "/api/pumps")).num_channels || 2; } catch (e) {}
    const opts = Array.from({ length: Math.max(2, n) }, (_, i) => `<option value="${i}">Push ${i + 1}</option>`).join("");
    $("lhs-water").innerHTML = opts; $("lhs-oil").innerHTML = opts;
    $("lhs-water").value = "0"; $("lhs-oil").value = "1";

    for (const el of lhsInputs()) {
      el.addEventListener("input", () => {
        // Points belong to the corridor they were drawn from: editing a vertex
        // discards them, so a stale sample can never be recorded.
        if (lhs.points.length) { lhsClearPoints(); lhsInfo(); }
        lhsDraw(); lhsUpdateButtons();
      });
    }
    for (const id of ["lhs-dir", "lhs-tracker"]) $(id).addEventListener("input", lhsUpdateButtons);
    $("lhs-tracker").addEventListener("change", () => { $("lhs-tracker").dataset.chosen = "1"; lhsUpdateButtons(); });
    $("lhs-design").addEventListener("change", lhsUpdateButtons);

    $("btn-lhs-generate").addEventListener("click", async () => {
      const rows = lhsRows();
      if (!rows) return;
      const btn = $("btn-lhs-generate");
      btn.disabled = true; btn.textContent = "Generating…";
      try {
        const seed = $("lhs-seed").value.trim();
        const g = await api("POST", "/api/oneoffs/lhs/generate",
          { rows, n: +$("lhs-n").value || 1000, seed: seed === "" ? null : +seed,
            design: $("lhs-design").value, boundary: $("lhs-boundary").checked });
        lhsClearPoints();
        lhs.polygon = g.polygon; lhs.points = g.run_points; lhs.nv = g.n_vertices; lhs.n = g.n;
        lhs.seed = g.seed;
        lhs.cov = g; lhs.design = g.design; lhs.boundary = !!g.boundary;
        $("lhs-seed").value = g.seed;
      } catch (e) { toast(`Generate: ${e.message}`, "err"); }
      btn.textContent = "Generate";
      lhsInfo(); lhsDraw(); lhsUpdateButtons();
    });

    $("btn-lhs-dir").addEventListener("click", async () => {
      try {
        const r = await api("POST", "/api/oneoffs/pick-dir");
        if (r.path) $("lhs-dir").value = r.path;
        lhsUpdateButtons();
      } catch (e) { toast(`${e.message}`, "err"); $("lhs-dir").focus(); }
    });

    $("btn-lhs-load").addEventListener("click", async () => {
      let path = "";
      try { path = (await api("POST", "/api/oneoffs/pick-file")).path; }
      catch (e) {
        // No native dialog on this server: fall back to the folder field.
        path = $("lhs-dir").value.trim();
        if (!path) return toast(`${e.message}`, "err");
      }
      if (!path) return;
      try {
        await lhsApplyConfig(await api("POST", "/api/oneoffs/lhs/load", { path }));
        toast(`Loaded: ${lhs.done.size}/${lhs.points.length} already recorded`, "ok");
      } catch (e) { toast(`Load config: ${e.message}`, "err"); }
    });

    // Everything that defines the run, as Record and Save config both send it.
    const lhsRequest = () => ({
        root: $("lhs-dir").value.trim(),
        rows: lhsRows(), points: lhs.points, n: lhs.n, n_vertices: lhs.nv,
        seed: lhs.seed, design: lhs.design,
        boundary: lhs.boundary,
        nn_min_mbar: lhs.cov?.nn_min_mbar, nn_mean_mbar: lhs.cov?.nn_mean_mbar,
        gap_max_mbar: lhs.cov?.gap_max_mbar,
        tracker: $("lhs-tracker").value,
        water_channel: +$("lhs-water").value, oil_channel: +$("lhs-oil").value,
        duration_s: +$("lhs-duration").value, settle_s: +$("lhs-settle").value,
        fps: +$("lhs-fps").value || 30,
        // The same request the Recording pane's Record button sends, so the
        // processed encoder is whatever the operator configured there.
        record_request: {
          bit_depth: +($("cam-bitdepth").value || 8),
          save_raw: $("rec-save-raw") ? $("rec-save-raw").checked : true,
          draw_roi: $("rec-draw-roi") ? $("rec-draw-roi").checked : true,
          overlay_scale: overlayScale(),
          encoder_settings: encoderSettings() },
    });

    $("btn-lhs-save").addEventListener("click", async () => {
      // No folder yet: ask for one first, as the folder button would.
      if (!$("lhs-dir").value.trim()) {
        try {
          const r = await api("POST", "/api/oneoffs/pick-dir");
          if (r.path) $("lhs-dir").value = r.path;
        } catch (e) { $("lhs-dir").focus(); return toast("Enter the output folder first", "err"); }
        if (!$("lhs-dir").value.trim()) return;
      }
      try {
        const r = await api("POST", "/api/oneoffs/lhs/save", lhsRequest());
        await lhsApplyConfig(r.config);
        toast(`Saved ${r.path}`, "ok");
      } catch (e) { toast(`Save config: ${e.message}`, "err"); }
    });

    $("btn-lhs-record").addEventListener("click", async () => {
      try {
        const r = await api("POST", "/api/oneoffs/lhs/start", lhsRequest());
        lhsApplyConfig(r.config);
        lhs.running = true;
        lhsShowStatus(r.status); lhsUpdateButtons();
      } catch (e) { setMsg($("lhs-status"), e.message, "err"); toast(`Characterization: ${e.message}`, "err"); }
    });

    $("btn-lhs-stop").addEventListener("click", async () => {
      $("btn-lhs-stop").disabled = true;
      setMsg($("lhs-status"), "Stopping, finishing the current recording…", "");
      try { lhsShowStatus(await api("POST", "/api/oneoffs/lhs/stop")); }
      catch (e) { toast(`Stop: ${e.message}`, "err"); }
      lhs.running = false; lhsUpdateButtons();
    });

    document.querySelector('.mini-tab[data-pane="oneoffs"]')
      ?.addEventListener("click", () => requestAnimationFrame(() => { lhsDraw(); lhsPoll(); }));
    window.addEventListener("resize", lhsDraw);
    $("lhs-box").closest("details")?.addEventListener("toggle", () => requestAnimationFrame(lhsDraw));
    lhsRefreshTrackers();
    lhsUpdateButtons(); lhsDraw();
    // Re-attach to a run that was started before this page loaded.
    try {
      const s = await api("GET", "/api/oneoffs/lhs/status");
      if (s.running) { lhs.running = true; await lhsPoll(); }
    } catch (e) {}
    setInterval(lhsPoll, 1000);
  }


  // ── One-Offs: On-Demand Deposition (manual) ──────────────
  // Five buttons that each run a script the operator wrote, two trackers for
  // feedback, and an optional loop (app/oneoffs/deposition.py) that chains
  // them. The loop runs on the server; this only starts, stops and displays it.
  var depoReady = false;   // var: loadScripts/loadTrackers may call in before init
  const DEPO_KEY = "maldi.depo";
  const DEPO_STAGES = ["check", "generate", "push", "move"];
  const DEPO_NUMBERS = { debounce_ms: "depo-debounce", settle_generate_ms: "depo-settle-gen",
    settle_push_ms: "depo-settle-push", max_pushes: "depo-max-pushes", timeout_s: "depo-timeout" };
  const depo = { slotActive: null, slotSince: 0, running: false, scriptRunning: false, status: null,
    scripts: [], droplets: [], lastCount: null, dropName: null, tip: { raw: null, since: 0, shown: null } };

  function depoSlotRows() { return Array.from(document.querySelectorAll("#depo-box .depo-slot")); }
  function depoSelects() { return [...depoSlotRows().map(r => r.querySelector("select")), $("depo-droplet"), $("depo-tip")]; }

  // `forSave` reads what the operator chose even if that script or tracker is
  // not in the list right now; the server gets only what exists.
  function depoSettings(forSave) {
    const pick = (sel) => (forSave ? (sel.dataset.want || "") : sel.value);
    const scripts = {};
    for (const r of depoSlotRows()) scripts[r.dataset.slot] = pick(r.querySelector("select"));
    const out = { scripts, trackers: { droplet: pick($("depo-droplet")), tip: pick($("depo-tip")) },
                  invert: $("depo-invert").checked };
    for (const [k, id] of Object.entries(DEPO_NUMBERS)) if ($(id).value !== "") out[k] = +$(id).value;
    return out;
  }

  function depoPersist() {
    try { localStorage.setItem(DEPO_KEY, JSON.stringify(depoSettings(true))); } catch (e) { /* per-viewer */ }
  }

  function depoFill(sel, names, blank) {
    const want = sel.dataset.want || "";
    sel.replaceChildren(new Option(blank, ""), ...names.map(n => new Option(n, n)));
    sel.value = names.includes(want) ? want : "";
  }

  function depoRefreshTrackers() {
    if (!depoReady) return;
    depoFill($("depo-droplet"), trackersCache.filter(t => t.type === "array").map(t => t.name), "None");
    depoFill($("depo-tip"), trackersCache.filter(t => t.type !== "array").map(t => t.name), "None");
  }

  async function depoRefreshScripts() {
    if (!depoReady) return;
    try {
      depo.scripts = (await api("GET", "/api/scripts")).scripts
        .filter(s => !(s.vars || []).length).map(s => s.name);
    } catch (e) { return; }
    for (const r of depoSlotRows()) depoFill(r.querySelector("select"), depo.scripts, "Choose script…");
  }

  function depoApply(cfg) {
    const sc = cfg.scripts || {}, tr = cfg.trackers || {};
    for (const r of depoSlotRows()) r.querySelector("select").dataset.want = sc[r.dataset.slot] || "";
    $("depo-droplet").dataset.want = tr.droplet || "";
    $("depo-tip").dataset.want = tr.tip || "";
    $("depo-invert").checked = !!cfg.invert;
    for (const [k, id] of Object.entries(DEPO_NUMBERS)) if (cfg[k] != null) $(id).value = cfg[k];
    depoRefreshTrackers();
    for (const r of depoSlotRows()) depoFill(r.querySelector("select"), depo.scripts, "Choose script…");
    depoPersist();
  }

  // The tip badge is debounced here the same way the loop debounces it, so
  // what the operator sees is what the loop acts on.
  function depoTipTick() {
    const badge = $("depo-tip-badge");
    const t = trackersCache.find(x => x.name === $("depo-tip").value);
    if (!t || typeof t.active !== "boolean") {
      badge.textContent = "–"; badge.className = "depo-badge"; depo.tip.shown = null; return;
    }
    const raw = t.active !== $("depo-invert").checked ? "water" : "oil";
    const now = performance.now();
    if (raw !== depo.tip.raw) { depo.tip.raw = raw; depo.tip.since = now; }
    if (depo.tip.shown == null || now - depo.tip.since >= (+$("depo-debounce").value || 0)) depo.tip.shown = raw;
    badge.textContent = depo.tip.shown.toUpperCase();
    badge.className = "depo-badge " + depo.tip.shown;
  }

  function depoFmtSize(d) {
    if (d.width_px == null) return "–";
    return d.um_per_px ? `${(d.width_px * d.um_per_px).toFixed(1)} µm` : `${d.width_px.toFixed(1)} px`;
  }
  function depoFmtVol(v) { return v == null ? "–" : `${v.toFixed(3)} nL`; }

  function depoDropletTick() {
    const t = trackersCache.find(x => x.name === $("depo-droplet").value);
    if (!t) {
      depo.lastCount = null; depo.droplets = [];
      for (const id of ["depo-size", "depo-volume", "depo-count"]) $(id).textContent = "–";
      $("depo-size-mean").textContent = $("depo-volume-mean").textContent = "";
      return;
    }
    if (depo.dropName !== t.name || depo.lastCount == null || t.count < depo.lastCount) {
      depo.dropName = t.name; depo.lastCount = t.count; depo.droplets = [];
    }
    if (t.count > depo.lastCount) {
      depo.lastCount = t.count;
      depo.droplets.push({ width_px: t.width_px, um_per_px: t.um_per_px, volume_nl: t.volume_nl });
      if (depo.droplets.length > 5) depo.droplets.shift();
    }
    $("depo-count").textContent = String(t.count ?? "–");
    const last = depo.droplets[depo.droplets.length - 1];
    if (!last) { $("depo-size").textContent = $("depo-volume").textContent = "–";
                 $("depo-size-mean").textContent = $("depo-volume-mean").textContent = ""; return; }
    const mean = (f) => {
      const v = depo.droplets.map(f).filter(x => x != null);
      return v.length ? v.reduce((a, b) => a + b, 0) / v.length : null;
    };
    $("depo-size").textContent = depoFmtSize(last);
    $("depo-volume").textContent = depoFmtVol(last.volume_nl);
    const w = mean(d => d.width_px), v = mean(d => d.volume_nl);
    $("depo-size-mean").textContent = w == null ? "" : `mean ${depoFmtSize({ width_px: w, um_per_px: last.um_per_px })}`;
    $("depo-volume-mean").textContent = v == null ? "" : `mean ${depoFmtVol(v)}`;
  }

  function depoRender(s) {
    depo.running = !!s.running; depo.scriptRunning = !!s.script_running;
    if (depo.slotActive && !s.script_running && performance.now() - depo.slotSince > 400) depo.slotActive = null;
    const locked = depo.running;
    for (const r of depoSlotRows()) {
      const btn = r.querySelector("button"), active = depo.slotActive === r.dataset.slot;
      btn.textContent = active ? "Stop" : btn.dataset.label;
      btn.classList.toggle("depo-active", active);
      btn.disabled = !active && (depo.running || depo.scriptRunning);
      r.querySelector("select").disabled = locked;
    }
    const loopBtn = $("btn-depo-loop");
    loopBtn.textContent = depo.running ? "Stop loop" : loopBtn.dataset.label;
    loopBtn.classList.toggle("depo-active", depo.running);
    loopBtn.classList.toggle("btn-go", !depo.running);
    loopBtn.disabled = !depo.running && depo.scriptRunning;
    for (const id of ["depo-droplet", "depo-tip", "depo-invert", ...Object.values(DEPO_NUMBERS),
                      "btn-depo-save", "btn-depo-load"]) $(id).disabled = locked;

    const at = DEPO_STAGES.indexOf(s.stage);
    document.querySelectorAll("#depo-flow li").forEach((li) => {
      const i = DEPO_STAGES.indexOf(li.dataset.stage);
      li.classList.toggle("on", s.running && i === at);
      li.classList.toggle("done", s.running && at >= 0 && i < at);
    });
    $("depo-pushes").textContent = s.running && s.pushes ? `×${s.pushes}` : "";
    const ph = $("depo-phase");
    ph.textContent = s.running && s.phase ? s.phase.toUpperCase() : "";
    ph.className = "depo-badge depo-badge-sm" + (s.running && s.phase ? " " + s.phase : "");
    $("depo-cycle").textContent = s.running || s.cycle ? `cycle ${s.cycle}${s.running ? " in progress" : " done"}` : "";
    if (s.error) setMsg($("depo-status"), s.error, "err");
    else setMsg($("depo-status"), s.running ? `Loop: ${s.stage || "…"}` : "", s.running ? "ok" : "");

    $("depo-history").replaceChildren(...(s.history || []).slice().reverse().map((h) => {
      const tr = document.createElement("tr");
      const d = h.droplet;
      for (const text of [h.cycle, h.phase, h.pushes, d ? depoFmtSize({ width_px: d.width_px, um_per_px: d.width_px ? d.width_um / d.width_px : null }) : "–",
                          d ? depoFmtVol(d.volume_nl) : "–"]) {
        const td = document.createElement("td"); td.textContent = String(text); tr.appendChild(td);
      }
      return tr;
    }));
  }

  async function depoPoll() {
    const visible = document.querySelector('.mini-pane[data-pane="oneoffs"]')?.classList.contains("active");
    if (!visible && !depo.slotActive && !depo.running) return;
    try {
      depo.status = await api("GET", "/api/oneoffs/deposition/status");
      depoRender(depo.status);
    } catch (e) { /* server restarting */ }
  }

  async function depoInit() {
    if (!$("depo-box")) return;
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem(DEPO_KEY) || "null"); } catch (e) { /* none */ }
    depoReady = true;
    if (saved) depoApply(saved);
    await depoRefreshScripts();
    depoRefreshTrackers();

    for (const sel of depoSelects()) sel.addEventListener("change", () => { sel.dataset.want = sel.value; depoPersist(); });
    for (const id of ["depo-invert", ...Object.values(DEPO_NUMBERS)]) $(id).addEventListener("change", depoPersist);

    for (const r of depoSlotRows()) {
      r.querySelector("button").addEventListener("click", async () => {
        const slot = r.dataset.slot, name = r.querySelector("select").value;
        try {
          if (depo.slotActive === slot) {
            await api("POST", "/api/scripts/stop");
          } else {
            if (!name) { toast("Choose a script for this button first", "err"); return; }
            depo.slotActive = slot; depo.slotSince = performance.now();
            await api("POST", `/api/scripts/${encodeURIComponent(name)}/run`);
          }
        } catch (e) { depo.slotActive = null; toast(e.message, "err"); }
        depoPoll();
      });
    }

    $("btn-depo-loop").addEventListener("click", async () => {
      try {
        if (depo.running) await api("POST", "/api/oneoffs/deposition/stop");
        else await api("POST", "/api/oneoffs/deposition/start", depoSettings(false));
      } catch (e) { toast(`Loop: ${e.message}`, "err"); }
      depoPoll();
    });

    // Both dialogs open in the recording folder; Save lets the operator type
    // the config's name there.
    const startDir = () => $("rec-dir")?.value.trim() || "";
    async function chooseFile(kind) {
      try { return (await api("POST", `/api/oneoffs/pick-${kind}`, { start: startDir() })).path; }
      catch (e) {
        toast(`${e.message}`, "err");
        return window.prompt("Config file (full path):", startDir() ? startDir() + "/" : "") || "";
      }
    }
    $("btn-depo-save").addEventListener("click", async () => {
      const path = await chooseFile("save");
      if (!path) return;
      try {
        const r = await api("POST", "/api/oneoffs/deposition/save", { path, config: depoSettings(true) });
        toast(`Saved ${r.path}`, "ok");
      } catch (e) { toast(`Save: ${e.message}`, "err"); }
    });
    $("btn-depo-load").addEventListener("click", async () => {
      const path = await chooseFile("file");
      if (!path) return;
      try {
        const r = await api("POST", "/api/oneoffs/deposition/load", { path });
        depoApply(r.config);
        toast(r.notes.length ? `Loaded; ${r.notes.join("; ")}` : "Loaded", r.notes.length ? "err" : "ok");
      } catch (e) { toast(`Load: ${e.message}`, "err"); }
    });

    document.querySelector('.mini-tab[data-pane="oneoffs"]')
      ?.addEventListener("click", () => { depoRefreshScripts(); depoRefreshTrackers(); depoPoll(); });
    setInterval(depoPoll, 500);
    setInterval(() => {
      if (document.querySelector('.mini-pane[data-pane="oneoffs"]')?.classList.contains("active")) {
        depoTipTick(); depoDropletTick();
      }
    }, 100);
    depoPoll();
  }

  // ── One-Offs: Array-wise (hybrid) ────────────────────────
  // A grid of cells on the slide (stage X by stage Z; Y is the slide-to-emitter
  // distance). Scripts run in a cell by hand, or across a selection with
  // per-cell variable values. Logic: app/oneoffs/gridarray.py.
  var gridReady = false;   // var: the script Save handler may call in before init
  const GRID_KEY = "maldi.grid";
  const GRID_FORM = { dir_x: "grid-dir-x", dir_z: "grid-dir-z", pitch_x_um: "grid-pitch-x",
    pitch_z_um: "grid-pitch-z", cols: "grid-cols", rows: "grid-rows",
    gap_left_um: "grid-gap-left", gap_right_um: "grid-gap-right" };
  const GRID_WAITS = { settle: "grid-w-settle", cell: "grid-w-cell", row: "grid-w-row", col: "grid-w-col" };
  const GRID_MARKERS = { offset_um: "grid-m-offset", length_um: "grid-m-length", channel: "grid-m-channel",
    pressure: "grid-m-pressure", y_um: "grid-m-y", thickness_um: "grid-m-thick", hatch_um: "grid-m-hatch",
    speed_um_s: "grid-m-speed" };
  const GRID_TEXT = { text: "grid-x-text", height_um: "grid-x-height", thickness_um: "grid-m-thick", hatch_um: "grid-m-hatch" };
  const GRID_IMAGE = { pulse_ms: "grid-i-pulse", delay_ms: "grid-i-delay", view: "grid-i-view" };
  const GRID_TRIGGER = { edge: "grid-t-edge", delay_ms: "grid-t-delay", min_gap_ms: "grid-t-gap" };
  const GRID_ARRAYS = { count: "grid-a-count", margin_um: "grid-a-margin", spacing_um: "grid-a-spacing" };
  const GRID_Y = "Y (µm)";       // the vars-table row that is the slide distance, not a script variable
  const EMITTER_WIDE_UM = 200, EMITTER_LONG_UM = 1000;   // the 3D view's stand-in, not a measurement
  const GRID_E = "E (kV/cm)";    // the same row, when Y is given as a field
  const gridS = { what: "grid", text: null, textErr: "", yUnit: "um", kv: 0, data: null, rev: -1, ups: 0.62, status: null, mode: "manual", sel: new Set(),
    detail: null, selecting: false, scripts: [], ramps: {}, hover: null, plan: null, layout: null,
    drag: null, folder: null, design: "ramp", lhsVars: {}, lhs: null, ws: [] };

  const gridDef = () => gridS.data && gridS.data.grid;
  const gridKey = (r, c) => `r${r}c${c}`;
  const gridRuns = key => ((gridS.data && gridS.data.cells[key]) || {}).runs || [];
  const gridDone = key => gridRuns(key).some(r => r.status === "done");
  const gridNum = id => { const v = $(id).value.trim(); return v === "" ? null : Number(v); };
  const gridUm = v => Math.abs(v) >= 1000 ? `${+(v / 1000).toFixed(3)} mm` : `${+v.toFixed(1)} µm`;
  const gridScriptVars = () => (gridS.scripts.find(s => s.name === $("grid-script-sel").value) || {}).vars || [];
  // Non-programmable: set by hand on the rig, declared in the script, recorded with every cell.
  const gridScriptNpv = () => (gridS.scripts.find(s => s.name === $("grid-script-sel").value) || {}).npv || {};
  const gridFmt = v => typeof v === "number" ? +v.toFixed(4) : v;
  // A variable's name with what it stands for: "D (µm)", "N", "P (mBar)".
  function gridLabel(name) {
    const u = ((gridS.scripts.find(s => s.name === $("grid-script-sel").value) || {}).units || {})[name];
    return u && u !== "int" ? `${name} (${u === "um" ? "µm" : u})` : name;
  }

  function gridPersist() {
    const pick = map => Object.fromEntries(Object.entries(map).map(([k, id]) => [k, $(id).value]));
    try {
      localStorage.setItem(GRID_KEY, JSON.stringify({
        mode: gridS.mode, script: $("grid-script-sel").value, ramps: gridS.ramps,
        waits: pick(GRID_WAITS), markers: pick(GRID_MARKERS), form: pick(GRID_FORM), what: gridS.what, text: pick(GRID_TEXT), image: pick(GRID_IMAGE),
        order: $("grid-order").value, serp: $("grid-serp").checked,
        speed: $("grid-speed").value, accel: $("grid-accel").value, split: $("grid-split").checked,
        trigger: { ...pick(GRID_TRIGGER), tracker: $("grid-t-tracker").dataset.want || "", keep: $("grid-t-keep").checked,
          dumps: $("grid-t-dumps").checked }, arrays: pick(GRID_ARRAYS),
        yUnit: gridS.yUnit, kv: gridS.kv, view3d: gridS.view3d, wsFit: $("grid-ws-fit").checked, center: $("grid-center").checked,
        design: gridS.design, lhsVars: gridS.lhsVars, reps: $("grid-lhs-reps").value, seed: $("grid-lhs-seed").value }));
    } catch (e) { /* per-viewer convenience only */ }
  }

  function gridRestore(saved) {
    if (!saved) return;
    const put = (map, vals) => { for (const [k, id] of Object.entries(map)) if (vals && vals[k] != null) $(id).value = vals[k]; };
    put(GRID_WAITS, saved.waits); put(GRID_MARKERS, saved.markers); put(GRID_FORM, saved.form);
    put(GRID_TRIGGER, saved.trigger); put(GRID_TEXT, saved.text); put(GRID_ARRAYS, saved.arrays); put(GRID_IMAGE, saved.image);
    $("grid-t-dumps").checked = (saved.trigger || {}).dumps !== false;
    gridS.what = ["text", "image"].includes(saved.what) ? saved.what : "grid";
    $("grid-t-tracker").dataset.want = (saved.trigger || {}).tracker || "";
    $("grid-t-keep").checked = !!(saved.trigger || {}).keep;
    $("grid-ws-fit").checked = saved.wsFit !== false;
    $("grid-center").checked = saved.center !== false;
    gridS.yUnit = saved.yUnit === "kv" ? "kv" : "um"; gridS.kv = Number(saved.kv) || 0;
    gridS.view3d = !!saved.view3d; $("btn-grid-3d").textContent = gridS.view3d ? "2D" : "3D";
    $("grid-canvas").classList.toggle("iso", gridS.view3d);
    if (saved.order) $("grid-order").value = saved.order;
    $("grid-serp").checked = saved.serp !== false;
    $("grid-speed").value = saved.speed || ""; $("grid-accel").value = saved.accel || "";
    $("grid-split").checked = !!saved.split;
    gridS.ramps = saved.ramps || {};
    gridS.mode = saved.mode === "auto" ? "auto" : "manual";
    gridS.design = ["lhs", "trigger"].includes(saved.design) ? saved.design : "ramp";
    gridS.lhsVars = saved.lhsVars || {};
    $("grid-lhs-reps").value = saved.reps || 1; $("grid-lhs-seed").value = saved.seed || "";
    $("grid-script-sel").dataset.want = saved.script || "";
  }

  // A 409 that starts NEEDS_CONFIRM is the server asking first: show why, and
  // send the same request again with the confirm flag only on a yes.
  async function gridAsk(send, title) {
    try { return await send(false); }
    catch (e) {
      if (!/^NEEDS_CONFIRM: /.test(e.message)) throw e;
      const ok = await askConfirm({ title, body: e.message.replace(/^NEEDS_CONFIRM: /, ""), okLabel: "Go ahead" });
      return ok ? send(true) : null;
    }
  }

  // The two gap fields are measured at the workspace's left and right edges (as
  // drawn). The server's grid holds the gap at column 0 and at the last column;
  // the slide is flat, so one pair gives the other along a straight line. This
  // is the edges' place, in µm from column 0; null with no workspace, when the
  // fields are the columns' own.
  function gridEdges(g) {
    if (!g || gridS.ws.length < 4) return null;
    const us = gridS.ws.map(([x]) => (x - g.origin_steps.x) * g.dir_x * g.um_per_step).sort((a, b) => a - b), n = us.length;
    const left = (us[0] + us[1]) / 2, right = (us[n - 2] + us[n - 1]) / 2;
    return right > left ? [left, right] : null;
  }
  // The gaps as typed, when the grid's own were worked out from them: kept with
  // the grid, or (a server from before that) by this browser. Null: the grid's
  // own are what was typed.
  function gridTypedGaps(g) {
    if (g.edge_gaps_um) return g.edge_gaps_um;
    try {
      const m = JSON.parse(localStorage.getItem("maldi.grid.gaps") || "null");
      return m && m.cells[0] === g.gap_left_um && m.cells[1] === g.gap_right_um ? m.typed : null;
    } catch (e) { return null; }
  }
  const gridLine = (x0, y0, x1, y1, x) => x1 === x0 ? y0 : y0 + (y1 - y0) * (x - x0) / (x1 - x0);

  function gridApply(payload) {
    gridS.data = payload.data; gridS.rev = payload.rev; gridS.ups = payload.um_per_step;
    gridS.folder = payload.folder; gridS.ws = payload.workspace || [];
    const g = gridDef(), wsCorners = (gridS.data.workspace || {}).corners || {};
    for (const b of $("grid-ws").querySelectorAll("button")) {
      const c = wsCorners[b.dataset.corner];
      b.classList.toggle("active", !!c); b.classList.toggle("auto", !!(c && c.auto));
      b.title = `Corner ${b.dataset.corner}: ${c && c.auto ? "worked out from the other three; press to set it to the stage position now" : "the stage position now"}`;
    }
    if (g) {
      for (const [k, id] of Object.entries(GRID_FORM)) $(id).value = g[k] ?? "";
      const typed = gridTypedGaps(g);
      if (typed) { $("grid-gap-left").value = typed[0] ?? ""; $("grid-gap-right").value = typed[1] ?? ""; }
      const o = g.origin_steps;
      const w = g.workspace_origin_steps;
      $("grid-origin").textContent = w
        ? `X ${w.x.toFixed(0)} · Z ${w.z.toFixed(0)} · Y ${o.y.toFixed(0)} steps · cell 0,0 at ${gridUm(Math.abs(o.x - w.x) * g.um_per_step)}, ${gridUm(Math.abs(o.z - w.z) * g.um_per_step)}`
        : `X ${+o.x.toFixed(0)} · Y ${+o.y.toFixed(0)} · Z ${+o.z.toFixed(0)} steps`;
    } else $("grid-origin").textContent = "no origin";
    for (const key of [...gridS.sel]) {
      const [r, c] = key.slice(1).split("c").map(Number);
      if (!g || r >= g.rows || c >= g.cols) gridS.sel.delete(key);
    }
    gridArrayButtons();
    gridDraw(); gridRenderDetail(); gridSelCount(); gridYHint(); gridTextPlan(); gridImagePlan();
  }

  // Laid-out arrays: one button each, the active one lit. Each array keeps its
  // own grid, cells and markers; the server swaps them in (gridarray.py).
  const gridArrayView = i => { const a = gridS.data.arrays; return i === a.active ? gridS.data : a.parked[i]; };
  function gridArrayButtons() {
    const a = gridS.data && gridS.data.arrays, box = $("grid-arrays");
    $("grid-arrays-row").hidden = !a;
    box.textContent = "";
    if (!a) return;
    a.parked.forEach((_, i) => {
      const v = gridArrayView(i), b = document.createElement("button");
      const cells = Object.values(v.cells || {}).filter(c => (c.runs || []).some(q => q.status === "done")).length;
      const marks = Object.values((v.markers || {}).corners || {}).filter(m => m.done).length;
      b.className = "btn btn-sm" + (i === a.active ? " active" : "");
      b.textContent = i + 1;
      b.title = `Array ${i + 1}: ${cells} cell(s) done, ${marks}/4 markers sprayed`;
      b.disabled = !!(gridS.status && gridS.status.busy);
      b.addEventListener("click", () => gridPickArray(i));
      box.appendChild(b);
    });
  }

  async function gridPickArray(i) {
    try {
      gridS.detail = null; gridS.plan = null; gridS.dumps = null;
      gridApply(await api("POST", "/api/oneoffs/grid/array", { index: i }));
    } catch (e) { toast(e.message, "err"); }
  }

  async function gridLayArrays() {
    const g = {};
    for (const [k, id] of Object.entries(GRID_FORM)) if (!k.startsWith("gap_")) g[k] = Number($(id).value);
    const layout = Object.fromEntries(Object.entries(GRID_ARRAYS).map(([k, id]) => [k, gridNum(id)]));
    const markers = { offset_um: gridNum("grid-m-offset"), length_um: gridNum("grid-m-length"),
      thickness_um: gridNum("grid-m-thick"), hatch_um: gridNum("grid-m-hatch") };
    try {
      const r = await gridAsk(confirm => api("POST", "/api/oneoffs/grid/arrays", { grid: g, layout, markers,
        gaps: [gridNum("grid-gap-left"), gridNum("grid-gap-right")], confirm }), "Start new arrays?");
      if (!r) return;
      gridS.detail = null; gridS.plan = null; gridS.dumps = null;
      gridApply(r); gridPersist();
      setMsg($("grid-msg"), `${layout.count || 3} arrays laid out; array 1 is active`, "ok");
    } catch (e) { setMsg($("grid-msg"), e.message, "err"); }
  }

  async function gridLoad() {
    if (!gridReady) return;
    try {
      gridApply(await api("POST", "/api/oneoffs/grid/load", { folder: $("rec-dir").value.trim() }));
      setMsg($("grid-msg"), "");
    } catch (e) { setMsg($("grid-msg"), e.message, "err"); }
  }

  async function gridDefine(origin) {
    const g = {};
    for (const [k, id] of Object.entries(GRID_FORM)) g[k] = k.startsWith("gap_") ? gridNum(id) : Number($(id).value);
    const left = g.gap_left_um, right = g.gap_right_um;
    if (left != null && right == null) g.gap_right_um = left;       // one gap: no tilt
    // At the workspace's edges they can only be turned into the columns' gaps
    // once the grid is placed, so they go in a second request.
    const later = left != null && gridS.ws.length >= 4;
    if (later) g.gap_left_um = g.gap_right_um = null;
    if (origin) $("grid-center").checked = false;     // placed by hand: Apply leaves it there
    const center = $("grid-center").checked;
    if (!center && !origin && gridDef()) g.workspace_origin_steps = gridDef().workspace_origin_steps;
    try {
      const r = await gridAsk(confirm => api("POST", "/api/oneoffs/grid/define",
        { grid: g, origin: origin ? "here" : undefined, center, confirm }), "Start a new grid?");
      if (r) {
        gridApply(r);
        let gaps = "";
        const d = gridDef(), e = later && gridEdges(d);
        if (later) {
          const at = u => e ? gridLine(e[0], left, e[1], right ?? left, u) : u ? right ?? left : left;
          const put = { gap_left_um: at(0), gap_right_um: at((d.cols - 1) * d.pitch_x_um), edge_gaps_um: [left, right] };
          try {
            localStorage.setItem("maldi.grid.gaps", JSON.stringify({ cells: [put.gap_left_um, put.gap_right_um], typed: [left, right] }));
          } catch (err) { /* the server keeps them too */ }
          try {
            gridApply(await api("POST", "/api/oneoffs/grid/define", { grid: { ...d, ...put, origin_steps: undefined } }));
          } catch (err) {                   // keep what was typed
            $("grid-gap-left").value = left; $("grid-gap-right").value = right ?? "";
            throw err;
          }
          gaps = ` · gap ${gridUm(put.gap_left_um)} at column 0, ${gridUm(put.gap_right_um)} at the last`;
        }
        gridPersist();
        setMsg($("grid-msg"), (origin ? "Origin set" : !center || !gridS.ws.length ? "Grid applied"
          : gridDef().centered ? "Grid applied, centered" : "Grid applied, not moved: cells have runs") + gaps, "ok");
      }
    } catch (e) { setMsg($("grid-msg"), e.message, "err"); }
  }

  // Marker lines in grid microns (u along the columns, v along the rows). A
  // sprayed marker is drawn where it went; the rest from the fields, with the
  // same geometry as marker_paths_um in gridarray.py.
  function gridMarkerPaths(g, markers = gridS.data.markers) {
    const off = gridNum("grid-m-offset") || 0, len = gridNum("grid-m-length") || 0;
    const thick = gridNum("grid-m-thick") || 0, hatch = gridNum("grid-m-hatch") || 0;
    const filled = thick > 0 && hatch > 0 && Math.max(thick, len) / hatch <= 300;
    const w = (g.cols - 1) * g.pitch_x_um, h = (g.rows - 1) * g.pitch_z_um, o = g.origin_steps;
    const recorded = (markers || {}).corners || {}, closed = g.dir_z > 0 ? "a" : "c";
    const paths = {};
    [["a", -1, -1], ["b", 1, -1], ["c", -1, 1], ["d", 1, 1]].forEach(([name, su, sv]) => {
      const rec = recorded[name] || {};
      if (rec.path_steps && (rec.done || rec.status === "running")) {
        paths[name] = rec.path_steps.map(p =>
          [(p.x - o.x) * g.dir_x * g.um_per_step, (p.z - o.z) * g.dir_z * g.um_per_step]);
        return;
      }
      const u = (su > 0 ? w : 0) + su * off, v = (sv > 0 ? h : 0) + sv * off;
      if (filled) {                       // hatch-filled: see marker_paths_um
        const pts = paths[name] = [];
        for (let k = Math.floor(thick / hatch + 1e-9); k >= 0; k--) {
          const d = k * hatch, leg = [[u + su * d, v - sv * len], [u + su * d, v + sv * d], [u - su * len, v + sv * d]];
          pts.push(...(k % 2 ? leg.reverse() : leg));
        }
        if (name === closed) {
          const gus = Math.min(len, 1.3 * off);
          pts.push([u, v]);
          for (let j = 1; j <= Math.floor(gus / hatch + 1e-9); j++) {
            const d = j * hatch, row = [[u, v - sv * d], [u - su * (gus - d), v - sv * d]];
            pts.push(...(j % 2 ? row : row.reverse()));
          }
        }
        return;
      }
      paths[name] = [[u - su * len, v], [u, v], [u, v - sv * len]];
      if (name === closed) paths[name].push(paths[name][0]);
    });
    return paths;
  }

  // The preview is to scale and always reads column 0 to N left to right: it is
  // the slide held with the triangle marker top-left. Rows follow the stage
  // (-Z moves it down, so later rows are higher up).
  function gridLayout() {
    const cv = $("grid-canvas"), corners = (gridS.data && gridS.data.workspace || {}).corners || {};
    const first = Object.values(corners)[0];
    // No grid yet: the workspace alone, the way round the form says.
    let g = gridDef() || (first && { rows: 0, cols: 0, origin_steps: first, um_per_step: gridS.ups,
      dir_x: +$("grid-dir-x").value, dir_z: +$("grid-dir-z").value,
      pitch_x_um: gridNum("grid-pitch-x") || 500, pitch_z_um: gridNum("grid-pitch-z") || 500 });
    if (!g) return null;
    if (gridS.what !== "grid") g = { ...g, rows: 0, cols: 0, dir_x: 1 };      // no array, and always seen from the emitter: it reads right
    const W = cv.clientWidth || 380, H = cv.clientHeight || 300;
    const L = 50, R = 12, T = 12, B = 40;
    const pw = g.pitch_x_um, ph = g.pitch_z_um, paths = g.rows ? gridMarkerPaths(g) : {};
    const um = p => [(p.x - g.origin_steps.x) * g.dir_x * g.um_per_step, (p.z - g.origin_steps.z) * g.dir_z * g.um_per_step];
    const ws = gridS.ws.map(([x, z]) => um({ x, z })), marks = Object.entries(corners).map(([n, p]) => [n, um(p)]);
    const texts = gridTexts().map(([color, pts]) => [color, pts.map(([x, z]) => um({ x, z }))]);
    const img = gridImageSpots().map(([x, z, ...rest]) => [...um({ x, z }), ...rest]);
    // The other laid-out arrays, in this one's microns: the box of their cells, and their markers.
    const arr = gridS.what === "grid" && gridS.data && gridS.data.arrays;
    const others = !arr ? [] : arr.parked.map((p, i) => {
      if (!p) return null;
      const h = p.grid, here = ([a, b]) => um({ x: h.origin_steps.x + h.dir_x * a / h.um_per_step,
        z: h.origin_steps.z + h.dir_z * b / h.um_per_step });
      const a0 = -h.pitch_x_um / 2, a1 = (h.cols - 0.5) * h.pitch_x_um, b0 = -h.pitch_z_um / 2, b1 = (h.rows - 0.5) * h.pitch_z_um;
      const mk = Object.entries(gridMarkerPaths(h, p.markers)).map(([n, pts]) => [n, pts.map(here)]);
      return { i, box: [[a0, b0], [a1, b0], [a1, b1], [a0, b1]].map(here), markers: mk,
        done: Object.fromEntries(Object.entries((p.markers || {}).corners || {}).map(([n, m]) => [n, !!m.done])) };
    }).filter(Boolean);
    // Everything drawn, in microns: the cell tiles and the markers.
    const box0 = [-pw / 2, Math.max(0.5, g.cols - 0.5) * pw, -ph / 2, Math.max(0.5, g.rows - 0.5) * ph];
    let [u0, u1, v0, v1] = gridS.what === "grid" ? box0 : [Infinity, -Infinity, Infinity, -Infinity];   // text, image: only what is drawn
    const showWs = $("grid-ws-fit").checked || !g.rows && gridS.what === "grid";
    const otherPts = showWs ? others.flatMap(o => [o.box, ...o.markers.map(m => m[1])]) : [];
    for (const pts of [...Object.values(paths), ...texts.map(q => q[1]), img, ...otherPts, ...(showWs ? [ws, marks.map(m => m[1])] : [])]) for (const [u, v] of pts) {
      u0 = Math.min(u0, u); u1 = Math.max(u1, u); v0 = Math.min(v0, v); v1 = Math.max(v1, v);
    }
    if (!(u1 > u0 && v1 > v0)) [u0, u1, v0, v1] = box0;
    let s = Math.min((W - L - R) / (u1 - u0), (H - T - B) / (v1 - v0), 40 / Math.max(pw, ph));
    let bw = (u1 - u0) * s, bh = (v1 - v0) * s, bx = L + (W - L - R - bw) / 2, by = T + (H - T - B - bh) / 2;
    const vs = g.dir_z > 0 ? 1 : -1, Z = !gridS.view3d && gridS.zoom;   // 2D zooms the layout, so it stays sharp; 3D zooms its view (gridIso)
    if (Z) { s *= Z.a; bw *= Z.a; bh *= Z.a; bx = Z.a * bx + Z.e; by = Z.a * by + Z.f; }
    const px = u => bx + (u - u0) * s, py = v => (vs > 0 ? by + (v - v0) * s : by + (v1 - v) * s);
    const markers = {};
    for (const [name, pts] of Object.entries(paths)) markers[name] = pts.map(([u, v]) => [px(u), py(v)]);
    const at = ([u, v]) => [px(u), py(v)];
    return { W, H, g, cw: pw * s, ch: ph * s, vs, bx, by, bw, bh, markers, paths, ws,
      others: others.map(o => ({ ...o, box: o.box.map(at), markers: o.markers.map(([n, pts]) => [n, pts.map(at)]) })),
      texts: texts.map(([color, pts]) => [color, pts.map(at)]), img: img.map(([u, v, ...rest]) => [px(u), py(v), ...rest]), wsPx: ws.map(at), marks: marks.map(([n, q]) => [n, at(q)]), s, spot: p => at(um(p)),
      cx: c => px(c * pw), cy: r => py(r * ph) };
  }

  // Every text stroke to draw, as [colour, [[x, z] steps]]: the one being
  // typed (red), then those sprayed (green) or being sprayed (amber).
  function gridTexts() {
    const out = gridS.what === "text" && gridS.text ? gridS.text.paths.map(p => ["#e03030", p]) : [];
    for (const rec of (gridS.data && gridS.data.texts) || []) {
      const now = rec.status === "running" ? rec.strokes.findIndex(k => !k.done) : -1;
      rec.strokes.forEach((k, i) => {
        if (k.done || i === now) out.push([k.done ? "#20e020" : "#ffb000", k.path_steps.map(p => [p.x, p.z])]);
      });
    }
    return out;
  }

  // Every image spot to draw, as [x, z steps, pulses, sprayed, radius µm]: the
  // loaded pattern (to come), then those sprayed.
  function gridImageSpots() {
    const out = [], plan = gridS.what === "image" && gridS.imagePlan, r = ((gridS.image || {}).spot_um || 150) / 2;
    if (plan) for (const [x, z, k] of plan.spots) out.push([x, z, k, false, r]);
    for (const rec of (gridS.data && gridS.data.images) || []) {
      const rr = (rec.settings.spot_um || 150) / 2;
      for (const [x, z, k] of rec.spots.slice(0, rec.done)) out.push([x, z, k, true, rr]);
    }
    return out;
  }

  // Ask the server where the text's strokes go, whenever that could have changed.
  async function gridTextPlan() {
    if (gridS.what !== "text" || !gridReady) return;
    const g = gridDef(), req = { text: $("grid-x-text").value };
    for (const k of ["height_um", "thickness_um", "hatch_um"]) req[k] = gridNum(GRID_TEXT[k]);
    const key = JSON.stringify([req, gridS.ws, g ? g.um_per_step : gridS.ups]);
    if (key === gridS.textKey) return;
    gridS.textKey = key;
    let plan = null, err = "";
    try { plan = await api("POST", "/api/oneoffs/grid/text/plan", req); }
    catch (e) { err = /not found|not allowed/i.test(e.message) ? "Restart the server to use Text" : e.message; }
    if (key !== gridS.textKey) return;      // typed on meanwhile
    gridS.text = plan; gridS.textErr = err;
    gridTextMsg(); gridDraw();
  }

  function gridTextMsg() {
    const s = gridS.status || {}, el = $("grid-x-msg"), p = gridS.text;
    if (s.busy) return setMsg(el, `${s.job}${s.total > 1 ? ` · ${s.done}/${s.total}` : ""}`, "ok");
    if (s.error || gridS.textErr) return setMsg(el, s.error || gridS.textErr, "err");
    if (!p) return setMsg(el, "");
    const speed = gridNum("grid-m-speed"), t = speed > 0 ? p.length_um / speed : 0;
    setMsg(el, `${gridUm(p.width_um)} × ${gridUm(p.height_um)}` + (t ? ` · about ${t < 90 ? `${Math.ceil(t)} s` : `${(t / 60).toFixed(1)} min`}` : "")
      + (p.outside ? " · outside the workspace" : ""), p.outside ? "err" : "");
  }

  function gridSet3d(on) {
    if (on !== gridS.view3d) gridS.zoom = null;    // 2D and 3D zoom different things
    gridS.view3d = on; $("btn-grid-3d").textContent = on ? "2D" : "3D";
    $("grid-canvas").classList.toggle("iso", on);
  }

  function gridSetWhat(what) {
    gridS.what = what; gridS.hover = null; gridS.zoom = null;
    for (const b of $("grid-what").querySelectorAll("button")) b.classList.toggle("active", b.dataset.what === what);
    $("grid-box").classList.toggle("text", what !== "grid");
    $("grid-box").classList.toggle("image", what === "image");
    if (what === "image") gridSet3d($("grid-i-view").value === "3d");
    gridDraw(); gridTextMsg(); gridTextPlan(); gridImagePlan();
  }

  async function gridText() {
    const req = { text: $("grid-x-text").value, settings: {} };
    for (const k of ["height_um", "thickness_um", "hatch_um"]) req[k] = gridNum(GRID_TEXT[k]);
    for (const k of ["channel", "pressure", "y_um", "speed_um_s"]) req.settings[k] = gridNum(GRID_MARKERS[k]);
    try {
      if (gridS.status && gridS.status.busy) await api("POST", "/api/oneoffs/grid/stop");
      else await gridAsk(confirm_rerun => api("POST", "/api/oneoffs/grid/text/start", { ...req, confirm_rerun }), "Spray anyway?");
    } catch (e) { toast(e.message.replace(/^BUSY: /, ""), "err"); }
    gridPoll();
  }

  // ── Image: a slidesplitter spot pattern ──
  function gridImageReq() {
    const im = gridS.image || {};
    return { name: im.name, spots: im.spots, width_um: im.width_um, height_um: im.height_um, spot_um: im.spot_um,
      pulse_ms: gridNum("grid-i-pulse"), delay_ms: gridNum("grid-i-delay") };
  }

  // The project keeps its spots in fitting order: print them as its export
  // does, nearest first from the top-left.
  function gridNearest(spots) {
    // ponytail: greedy nearest neighbour, O(n²), the same as slidesplitter's export
    const left = spots.filter(p => p[2] > 0).map(p => [...p]), out = [];
    let cx = 0, cy = 0;
    while (left.length) {
      let bi = 0, bd = Infinity;
      left.forEach((p, i) => { const d = (p[0] - cx) ** 2 + (p[1] - cy) ** 2; if (d < bd) { bd = d; bi = i; } });
      const p = left.splice(bi, 1)[0]; out.push(p); [cx, cy] = p;
    }
    return out;
  }

  // slidesplitter's deposit preview, speckle on (pattern.html drawDeposit): each
  // pulse sprays m dots into its spot's disk, denser at the centre (exp(-3 rho^q)),
  // Pareto-bright and dimmer at the rim, dots of one pulse kept sep µm apart.
  // Drawn once into a bitmap in the pattern's microns: white, the deposit as alpha.
  function gridSpeckle(im) {
    const L = im.look || {}, key = [im.name, im.spots.length, JSON.stringify(L)].join();
    if (gridS.speckle && gridS.speckle.key === key) return gridS.speckle;
    const val = (k, d) => (L[k] != null && L[k] !== "" && isFinite(L[k]) ? +L[k] : d);
    const W = im.width_um, H = im.height_um, px = 2400 / Math.max(W, H);   // slidesplitter's 2× zoom, for zooming in
    const cw = Math.max(1, Math.round(W * px)), ch = Math.max(1, Math.round(H * px)), acc = new Float32Array(cw * ch);
    const a = val("a", 0.9), e = val("e", 0.1), m = Math.max(0, Math.round(val("m", 100))), A = Math.max(0, Math.min(1, val("A", 0.9)));
    const rd = Math.max(0.5, val("d", 4.5) / 2 * px), sep = Math.max(0, val("sep", 8)), sep2 = sep * sep, cell = Math.max(1, sep * 2.5);
    const R = (im.spot_um || 150) / 2, q = 2 / (1 - a), flat = a >= 0.999, KP = 2.5, BMED = Math.pow(2, 1 / KP);
    const dim = rho => 1 - (1 - e) * rho * rho;
    const rng = seed => () => { seed = seed + 0x6D2B79F5 | 0; let t = Math.imul(seed ^ seed >>> 15, 1 | seed); t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t; return ((t ^ t >>> 14) >>> 0) / 4294967296; };
    const splat = (X, Y, rad, al) => {
      if (rad <= 0.75) {   // sub-pixel dot: its area, shared bilinearly between the 4 nearest pixels
        const v = al * Math.min(1, Math.PI * rad * rad), fx = X - 0.5, fy = Y - 0.5, x0 = Math.floor(fx), y0 = Math.floor(fy), wx = fx - x0, wy = fy - y0;
        const add = (xx, yy, w) => { if (xx >= 0 && yy >= 0 && xx < cw && yy < ch) acc[yy * cw + xx] += v * w; };
        add(x0, y0, (1 - wx) * (1 - wy)); add(x0 + 1, y0, wx * (1 - wy)); add(x0, y0 + 1, (1 - wx) * wy); add(x0 + 1, y0 + 1, wx * wy);
        return;
      }
      const xa = Math.max(0, Math.floor(X - rad)), xb = Math.min(cw - 1, Math.ceil(X + rad)), ya = Math.max(0, Math.floor(Y - rad)), yb = Math.min(ch - 1, Math.ceil(Y + rad));
      for (let yy = ya; yy <= yb; yy++) for (let xx = xa; xx <= xb; xx++) {
        const c = rad + 0.5 - Math.hypot(xx + 0.5 - X, yy + 0.5 - Y);
        if (c > 0) acc[yy * cw + xx] += al * Math.min(1, c);
      }
    };
    // ponytail: ~1 µs a dot on the page's thread (about a second for 7000 pulses), once per pattern
    im.spots.forEach(([x, y, k], idx) => {
      const r = rng(idx * 2654435761 + 1);
      for (let pulse = 0; pulse < k; pulse++) {
        const placed = new Map();
        for (let d = 0, tries = 0; d < m && tries < m * 60; tries++) {
          const rho = Math.sqrt(r()), t = r() * 2 * Math.PI;
          if (!flat && r() > Math.exp(-3 * rho ** q)) continue;
          const ux = x + R * rho * Math.cos(t), uy = y + R * rho * Math.sin(t), b = Math.min(64, Math.pow(1 - r(), -1 / KP)) * dim(rho) / BMED;
          const f = Math.min(2.5, Math.max(0.4, Math.pow(b, 0.6)));
          if (sep > 0) {
            const gx = Math.floor(ux / cell), gy = Math.floor(uy / cell);
            let hit = false;
            for (let j = -1; j <= 1 && !hit; j++) for (let i = -1; i <= 1 && !hit; i++)
              for (const [qx, qy, qf] of placed.get((gx + i) * 65536 + gy + j) || [])
                if ((qx - ux) ** 2 + (qy - uy) ** 2 < sep2 * ((f + qf) / 2) ** 2) { hit = true; break; }
            if (hit) continue;
            const kk = gx * 65536 + gy; (placed.get(kk) || placed.set(kk, []).get(kk)).push([ux, uy, f]);
          }
          const al = Math.min(1, A * b);
          if (al > 0) splat(ux * px, uy * px, rd * f, al);
          d++;
        }
      }
    });
    const cv = document.createElement("canvas"); cv.width = cw; cv.height = ch;
    const c2 = cv.getContext("2d"), id = c2.createImageData(cw, ch);
    for (let i = 0; i < acc.length; i++) { id.data[4 * i] = id.data[4 * i + 1] = id.data[4 * i + 2] = 255; id.data[4 * i + 3] = Math.round(Math.min(1, acc[i]) * 255); }
    c2.putImageData(id, 0, 0);
    return (gridS.speckle = { key, cv, W, H });
  }

  // Its spot export (.json) or its project (.pattern.json).
  async function gridLoadImage(file) {
    try {
      const d = JSON.parse(await file.text());
      let im;
      if (d.kind === "slidesplitter-pattern") {
        const c = d.controls || {};
        im = { spots: gridNearest(d.spots || []), width_um: c.W * 1000, height_um: c.H * 1000, spot_um: +c.D,
          pulse_ms: +c.pw, delay_ms: +c.dis, pressure: +c.pr, look: { a: c.aN, e: c.eB, m: c.spN, d: c.spD, A: c.spA, sep: c.spS } };
      } else if (Array.isArray(d.spots)) {
        im = { spots: d.spots.map(p => [p.x_um, p.y_um, p.pulses]), width_um: d.width_um, height_um: d.height_um,
          spot_um: d.spot_diameter_um, pulse_ms: d.pulse_width_ms, delay_ms: d.cone_gone_ms, pressure: d.pressure_mbar,
          look: { a: d.spot_profile_alpha, e: d.edge_brightness, m: d.speckles_per_pulse, d: d.speckle_um, A: d.speckle_alpha } };   // dot spacing is not exported: 8 µm
      } else throw new Error("not a slidesplitter pattern");
      im.name = file.name;
      if (im.pulse_ms > 0) $("grid-i-pulse").value = im.pulse_ms;
      if (im.delay_ms >= 0) $("grid-i-delay").value = im.delay_ms;
      gridSetImage(im); gridPersist();
    } catch (e) { toast(`${file.name}: ${e.message}`, "err"); }
  }

  function gridSetImage(im) {
    gridS.image = im || null; gridS.imageKey = null; gridS.imagePlan = null;
    $("grid-i-name").textContent = im ? im.name : "no pattern";
    $("grid-i-name").title = im ? `${im.spots.length} spots${im.pressure ? `, made for ${im.pressure} mBar` : ""}` : "";
    try { localStorage.setItem(GRID_KEY + ".image", JSON.stringify(gridS.image)); } catch { /* too big to keep: load it again after a reload */ }
    gridImagePlan();
  }

  async function gridImagePlan() {
    if (gridS.what !== "image" || !gridReady) return;
    if (!gridS.image) { gridS.imageErr = ""; gridImageMsg(); return gridDraw(); }
    const g = gridDef(), req = gridImageReq();
    const key = JSON.stringify([req.name, req.spots.length, req.pulse_ms, req.delay_ms, gridS.ws, g ? [g.um_per_step, g.gap_right_um] : gridS.ups]);
    if (key === gridS.imageKey) return;
    gridS.imageKey = key;
    let plan = null, err = "";
    try { plan = await api("POST", "/api/oneoffs/grid/image/plan", req); }
    catch (e) { err = /not found|not allowed/i.test(e.message) ? "Restart the server to use Image" : e.message; }
    if (key !== gridS.imageKey) return;      // changed meanwhile
    gridS.imagePlan = plan; gridS.imageErr = err;
    gridImageMsg(); gridDraw();
  }

  function gridImageMsg() {
    const s = gridS.status || {}, el = $("grid-i-msg"), p = gridS.imagePlan, im = gridS.image, bar = $("grid-i-prog");
    const hms = sec => { const t = Math.max(0, Math.round(sec)); return `${Math.floor(t / 3600)}:${String(Math.floor(t / 60) % 60).padStart(2, "0")}:${String(t % 60).padStart(2, "0")}`; };
    // A spray running: pulses done, time so far, and time left at the rate so far (the estimate until the first spot).
    const rec = s.busy && ((gridS.data && gridS.data.images) || []).find(r => r.status === "running");
    bar.hidden = !rec;
    if (rec) {
      const pulses = n => rec.spots.slice(0, n).reduce((t, q) => t + q[2], 0);
      const all = pulses(rec.spots.length), done = pulses(rec.done);
      const r0 = (rec.resumes || []).at(-1), base = r0 ? pulses(r0.done) : 0;   // resumed: the rate since then
      const took = (Date.now() - Date.parse(r0 ? r0.at : rec.started)) / 1000;
      const left = done > base ? took * (all - done) / (done - base) : Math.max(0, (p ? p.time_s * (all - done) / all : 0) - took);
      bar.value = all ? done / all : 0;
      return setMsg(el, `${rec.done}/${rec.spots.length} spots, ${done}/${all} pulses · ${hms(took)} · about ${hms(left)} left`, "ok");
    }
    if (s.busy) return setMsg(el, `${s.job}${s.total > 1 ? ` · ${s.done}/${s.total}` : ""}`, "ok");
    if (s.error || gridS.imageErr) return setMsg(el, s.error || gridS.imageErr, "err");
    if (!p || !im) return setMsg(el, "");
    setMsg(el, `${gridUm(im.width_um)} × ${gridUm(im.height_um)} · ${p.spots.length} spots, ${p.pulses} pulses · about ${hms(p.time_s)}`
      + (p.tilt ? "" : " · no tilt (Apply grid with both gaps)") + (p.outside ? " · outside the workspace" : "")
      + (im.pressure > 0 && im.pressure !== gridNum("grid-m-pressure") ? ` · made for ${im.pressure} mBar` : ""), p.outside ? "err" : "");
  }

  async function gridImage() {
    const req = { ...gridImageReq(), settings: {} };
    for (const k of ["channel", "pressure", "y_um"]) req.settings[k] = gridNum(GRID_MARKERS[k]);
    try {
      if (gridS.status && gridS.status.busy) await api("POST", "/api/oneoffs/grid/stop");
      else await gridAsk(confirm_rerun => api("POST", "/api/oneoffs/grid/image/start", { ...req, confirm_rerun }), "Spray anyway?");
    } catch (e) { toast(e.message.replace(/^BUSY: /, ""), "err"); }
    gridPoll();
  }

  // Inside the marked workspace? Grid microns in, checked in stage steps, with
  // the same slack as in_workspace in gridarray.py. No workspace: everything is.
  function gridInWs(g, u, v) {
    const x = g.origin_steps.x + g.dir_x * u / g.um_per_step, z = g.origin_steps.z + g.dir_z * v / g.um_per_step;
    return gridS.ws.every(([ax, az], i) => {
      const [bx, bz] = gridS.ws[(i + 1) % gridS.ws.length], len = Math.hypot(bx - ax, bz - az);
      return !len || ((bx - ax) * (z - az) - (bz - az) * (x - ax)) / len >= -10;
    });
  }

  // The workspace's size, the room around the array, and what falls outside.
  function gridWsMsg(lay) {
    const el = $("grid-ws-msg");
    if (!lay || !lay.ws.length) { setMsg(el, lay && lay.marks.length ? "mark the opposite corner" : ""); return; }
    const g = lay.g, us = lay.ws.map(p => p[0]), vs = lay.ws.map(p => p[1]), mm = v => +(v / 1000).toFixed(2);
    const U0 = Math.min(...us), U1 = Math.max(...us), V0 = Math.min(...vs), V1 = Math.max(...vs);
    let text = `${mm(U1 - U0)} × ${mm(V1 - V0)} mm`, bad = [];
    if (g.rows) {
      const lo = -V0, hi = V1 - (g.rows - 1) * g.pitch_z_um;
      text += ` · room L ${mm(-U0)} R ${mm(U1 - (g.cols - 1) * g.pitch_x_um)} T ${mm(lay.vs > 0 ? lo : hi)} B ${mm(lay.vs > 0 ? hi : lo)}`;
      let n = 0;
      for (let r = 0; r < g.rows; r++) for (let c = 0; c < g.cols; c++) if (!gridInWs(g, c * g.pitch_x_um, r * g.pitch_z_um)) n++;
      if (n) bad.push(`${n} cell${n > 1 ? "s" : ""} outside`);
      const out = Object.entries(lay.paths).filter(([, pts]) => !pts.every(([u, v]) => gridInWs(g, u, v)));
      if (out.length) bad.push(`${out.length} marker${out.length > 1 ? "s" : ""} outside`);
    }
    setMsg(el, [text, ...bad].join(" · "), bad.length ? "err" : "");
  }

  // How long the markers still to spray will take.
  function gridMarkerTime(lay) {
    const speed = gridNum("grid-m-speed"), corners = (gridS.data && gridS.data.markers || {}).corners || {};
    let um = 0;
    for (const [name, pts] of Object.entries(lay ? lay.paths : {})) if (!(corners[name] || {}).done)
      for (let i = 1; i < pts.length; i++) um += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]);
    const s = speed > 0 ? um / speed : 0;
    $("grid-m-msg").textContent = s ? `about ${s < 90 ? `${Math.ceil(s)} s` : `${(s / 60).toFixed(1)} min`}` : "";
  }

  // The cell under the emitter, from the stage's X and Z (Y is the distance).
  function gridHere() {
    const g = gridDef(), p = gridS.status && gridS.status.position;
    if (!g || !p) return null;
    const o = g.origin_steps;
    const c = Math.round((p.x - o.x) * g.dir_x * g.um_per_step / g.pitch_x_um);
    const r = Math.round((p.z - o.z) * g.dir_z * g.um_per_step / g.pitch_z_um);
    return r >= 0 && r < g.rows && c >= 0 && c < g.cols ? gridKey(r, c) : null;
  }

  function gridHit(e) {
    const lay = gridS.layout;
    if (!lay) return null;
    const rect = $("grid-canvas").getBoundingClientRect();
    let x = e.clientX - rect.left, y = e.clientY - rect.top;
    const g = lay.g, M = gridS.iso && gridS.iso.actual;
    if (M) { const q = M.inverse().transformPoint(new DOMPoint(x, y)); x = q.x; y = q.y; }   // 3D: on the actual plane
    // "+ 0" turns a rounded -0 into 0.
    const col = Math.round((x - lay.cx(0)) / lay.cw) + 0;
    const row = Math.round((y - lay.cy(0)) / (lay.vs * lay.ch)) + 0;
    const inX = col >= 0 && col < g.cols, inY = row >= 0 && row < g.rows;
    if (inX && inY) return { row, col, key: gridKey(row, col) };
    for (const [name, pts] of Object.entries(lay.markers))
      for (let i = 1; i < pts.length; i++) {      // within 5 px of a leg
        const [ax, ay] = pts[i - 1], [bx, by] = pts[i];
        if (x >= Math.min(ax, bx) - 5 && x <= Math.max(ax, bx) + 5
          && y >= Math.min(ay, by) - 5 && y <= Math.max(ay, by) + 5) return { marker: name };
      }
    if (inX && y >= lay.by + lay.bh && y < lay.by + lay.bh + 18) return { col };
    if (inY && x < lay.bx && x > lay.bx - 24) return { row };
    return null;
  }

  // gridDraw draws everything that stands still into a layer, when something
  // changes; gridPaint puts the layer on screen with what follows the stage
  // over it. Only gridPaint runs at the stage's 30 Hz, so a big grid costs no
  // more per frame than a small one.
  function gridDraw() {
    const cv = $("grid-canvas");
    if (!cv) return;
    const layer = gridS.layer = gridS.layer || document.createElement("canvas");
    const dpr = window.devicePixelRatio || 1;
    const W = cv.clientWidth || 380, H = cv.clientHeight || 300;
    if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) {
      cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
    }
    if (layer.width !== cv.width || layer.height !== cv.height) { layer.width = cv.width; layer.height = cv.height; }
    const ctx = layer.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    ctx.font = "10px monospace";
    const lay = gridS.layout = gridLayout();
    gridWsMsg(lay); gridMarkerTime(lay);
    if (!lay) {
      ctx.fillStyle = "#777"; ctx.textAlign = "center";
      ctx.fillText(gridS.what !== "grid" ? "Mark the workspace's corners" : "Set origin, then Apply grid", W / 2, H / 2);
      gridPaint();
      return;
    }
    const { g, cw, ch } = lay, auto = gridS.mode === "auto";
    const gap = Math.min(cw, ch) >= 7 ? 1 : 0, current = gridS.status && gridS.status.busy ? gridS.status.cell : null;
    const selRows = new Set(), selCols = new Set();
    if (lay.wsPx.length) {
      ctx.beginPath();
      lay.wsPx.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
      ctx.closePath();
      ctx.fillStyle = "rgba(64,160,255,0.07)"; ctx.fill();
      ctx.strokeStyle = "#4aa0e0"; ctx.lineWidth = 1; ctx.setLineDash([5, 4]); ctx.stroke(); ctx.setLineDash([]);
    }
    // The other arrays, dimmed and numbered: press a number above to work on one.
    const line = pts => { ctx.beginPath(); pts.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y))); };
    for (const o of lay.others) {
      line(o.box); ctx.closePath();
      ctx.fillStyle = "rgba(255,255,255,0.05)"; ctx.fill();
      ctx.strokeStyle = "#666"; ctx.lineWidth = 1; ctx.stroke();
      for (const [n, pts] of o.markers) {
        ctx.strokeStyle = o.done[n] ? "rgba(32,224,32,0.55)" : "rgba(224,48,48,0.55)"; line(pts); ctx.stroke();
      }
      const mx = o.box.reduce((t, q) => t + q[0], 0) / 4, my = o.box.reduce((t, q) => t + q[1], 0) / 4;
      ctx.fillStyle = "#aaa"; ctx.textAlign = "center"; ctx.font = "bold 14px monospace";
      ctx.fillText(o.i + 1, mx, my + 5); ctx.font = "10px monospace";
    }
    for (let r = 0; r < g.rows; r++) for (let c = 0; c < g.cols; c++) {
      const key = gridKey(r, c), runs = gridRuns(key), done = runs.some(q => q.status === "done");
      const x = lay.cx(c) - cw / 2 + gap, y = lay.cy(r) - ch / 2 + gap, w = cw - 2 * gap, h = ch - 2 * gap;
      const picked = auto && gridS.sel.has(key);
      if (picked) { selRows.add(r); selCols.add(c); }
      ctx.fillStyle = picked ? "#e03030" : done ? "#20a040" : runs.length ? "#7a5a10" : gridS.view3d ? "#48535e" : "#2c2c2c";
      ctx.fillRect(x, y, w, h);
      if (gridS.ws.length && !gridInWs(g, c * g.pitch_x_um, r * g.pitch_z_um)) {   // outside the workspace
        ctx.strokeStyle = "#ff5050"; ctx.lineWidth = 1; ctx.beginPath();
        ctx.moveTo(x, y); ctx.lineTo(x + w, y + h); ctx.moveTo(x + w, y); ctx.lineTo(x, y + h); ctx.stroke();
      }
      if (picked && done && Math.min(w, h) >= 8) { ctx.fillStyle = "#20a040"; ctx.fillRect(x + w / 2 - 2, y + h / 2 - 2, 4, 4); }
      if (runs.some(q => q.lossy) && Math.min(w, h) >= 12) { ctx.fillStyle = "#ffb000"; ctx.textAlign = "center"; ctx.fillText("!", x + w - 4, y + 9); }
      if (key === gridS.detail) { ctx.strokeStyle = "#fff"; ctx.lineWidth = 1.5; ctx.strokeRect(x - 0.5, y - 0.5, w + 1, h + 1); }
    }
    // Each auto run's cells inside one thin outline; the hovered cell's run is lit.
    const hoverKey = gridS.hover && gridS.hover.key, lit = hoverKey ? gridLastAuto(hoverKey) : null;
    const inGrid = k => { const [r, c] = k.slice(1).split("c").map(Number); return r < g.rows && c < g.cols; };
    const here = (gridS.data.arrays || {}).active;    // only this array's runs
    const runs = (gridS.data.auto_runs || []).filter(a => (a.cells || []).length && (a.array ?? null) === (here ?? null));
    for (const a of [...runs.filter(a => a.id !== lit), ...runs.filter(a => a.id === lit)]) {
      const set = new Set(a.cells.filter(inGrid));
      ctx.strokeStyle = a.id === lit ? "#d8a8ff" : "rgba(190,150,255,0.45)";
      ctx.lineWidth = a.id === lit ? 2 : 1;
      ctx.beginPath();
      for (const k of set) {
        const [r, c] = k.slice(1).split("c").map(Number);
        const x0 = lay.cx(c) - cw / 2, x1 = lay.cx(c) + cw / 2;
        const yA = lay.cy(r) - lay.vs * ch / 2, yB = lay.cy(r) + lay.vs * ch / 2;   // toward r-1, r+1
        const edge = (x, y, X, Y) => { ctx.moveTo(x, y); ctx.lineTo(X, Y); };
        if (!set.has(gridKey(r, c - 1))) edge(x0, yA, x0, yB);
        if (!set.has(gridKey(r, c + 1))) edge(x1, yA, x1, yB);
        if (!set.has(gridKey(r - 1, c))) edge(x0, yA, x1, yA);
        if (!set.has(gridKey(r + 1, c))) edge(x0, yB, x1, yB);
      }
      ctx.stroke();
    }
    // Selecting: what a click (or the drag in progress) would change, before it does.
    if (auto && gridS.selecting && gridS.hover) {
      const t = gridSelTargets(gridS.hover, gridS.drag);
      if (t) {
        ctx.fillStyle = t.add ? "rgba(255,90,90,0.45)" : "rgba(10,10,10,0.6)";
        for (const k of t.keys) {
          const [r, c] = k.slice(1).split("c").map(Number);
          ctx.fillRect(lay.cx(c) - cw / 2 + gap, lay.cy(r) - ch / 2 + gap, cw - 2 * gap, ch - 2 * gap);
        }
      }
    }
    if (hoverKey) {                         // the cell under the mouse
      const [r, c] = hoverKey.slice(1).split("c").map(Number);
      ctx.strokeStyle = "rgba(255,255,255,0.7)"; ctx.lineWidth = 1;
      ctx.strokeRect(lay.cx(c) - cw / 2 + 0.5, lay.cy(r) - ch / 2 + 0.5, cw - 1, ch - 1);
    }
    // Line numbers, outside the markers; a line holding a selected cell is lit.
    // Not in 3D: skewed, they cannot be read.
    if (!gridS.view3d) {
    ctx.textAlign = "center";
    for (let c = 0; c < g.cols; c += Math.ceil((g.cols > 100 ? 22 : 13) / cw)) {
      ctx.fillStyle = selCols.has(c) ? "#ff7070" : "#999";
      ctx.fillText(c, lay.cx(c), lay.by + lay.bh + 12);
    }
    ctx.textAlign = "right";
    for (let r = 0; r < g.rows; r += Math.ceil(11 / ch)) {
      ctx.fillStyle = selRows.has(r) ? "#ff7070" : "#999";
      ctx.fillText(r, lay.bx - 5, lay.cy(r) + 3);
    }
    // Overall size: width under the grid, height on its left.
    ctx.fillStyle = "#bbb"; ctx.textAlign = "center";
    if (gridS.what !== "grid") { if (!lay.wsPx.length) ctx.fillText("Mark the workspace's corners", W / 2, lay.by + lay.bh + 27); }
    else if (!g.rows) ctx.fillText(lay.wsPx.length ? "Apply grid to place the array" : "Set origin, then Apply grid", W / 2, lay.by + lay.bh + 27);
    else {
    ctx.fillText(`X  ${gridUm((g.cols - 1) * g.pitch_x_um)}`, (lay.cx(0) + lay.cx(g.cols - 1)) / 2, lay.by + lay.bh + 27);
    ctx.save(); ctx.translate(lay.bx - 34, (lay.cy(0) + lay.cy(g.rows - 1)) / 2); ctx.rotate(-Math.PI / 2);
    ctx.fillText(`Z  ${gridUm((g.rows - 1) * g.pitch_z_um)}`, 0, 0); ctx.restore();
    }
    }
    // Alignment markers: red until sprayed, green after, amber while spraying.
    const corners = (gridS.data.markers || {}).corners || {};
    ctx.lineWidth = gridNum("grid-m-thick") > 0 ? 1 : 2; ctx.lineJoin = "round";
    for (const [name, pts] of Object.entries(lay.markers)) {
      ctx.strokeStyle = current === `marker_${name}` ? "#ffb000" : (corners[name] || {}).done ? "#20e020" : "#e03030";
      ctx.beginPath();
      pts.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
      ctx.stroke();
    }
    // A trigger run's start and end points, and the way to and from its cells.
    const dm = gridDumpsShown() && gridS.dumps;
    for (const [k, color] of dm ? [["start", "#40e080"], ["end", "#ffa040"]] : []) {
      const d = dm[k], [r, c] = d.cell.slice(1).split("c").map(Number), cell = [lay.cx(c), lay.cy(r)];
      const way = [lay.spot(d.target_steps), ...d.via.map(lay.spot)];
      const pts = k === "start" ? [...way, cell] : [cell, ...way.slice(1), way[0]];
      ctx.strokeStyle = color; ctx.lineWidth = 1.5;
      if (gridS.design === "trigger") { ctx.setLineDash([3, 3]); line(pts); ctx.stroke(); ctx.setLineDash([]); }   // the run's own way
      const [x, y] = way[0];
      ctx.beginPath(); ctx.arc(x, y, 4, 0, 7); ctx.stroke();
      ctx.fillStyle = color; ctx.textAlign = "center"; ctx.fillText(k === "start" ? "S" : "E", x, y - 7);
    }
    // The pattern to come, as slidesplitter predicts it: its speckle bitmap, put
    // where the server placed the spots (the pattern's two extreme spots on each axis).
    const plan = lay.img.filter(q => !q[3]), src = plan.length > 1 && gridS.image ? gridS.image.spots.filter(p => p[2] > 0) : [];
    let speck = false;
    if ($("grid-i-view").value === "speckle" && src.length === plan.length && plan.length > 1) {
      const ext = (j, sgn) => src.reduce((b, p, i) => (sgn * (p[j] - src[b][j]) > 0 ? i : b), 0);
      const i0 = ext(0, -1), i1 = ext(0, 1), j0 = ext(1, -1), j1 = ext(1, 1);
      if (src[i1][0] > src[i0][0] && src[j1][1] > src[j0][1]) {
        const ax = (plan[i1][0] - plan[i0][0]) / (src[i1][0] - src[i0][0]), ay = (plan[j1][1] - plan[j0][1]) / (src[j1][1] - src[j0][1]);
        const sp = gridSpeckle(gridS.image);
        ctx.save(); ctx.transform(ax, 0, 0, ay, plan[i0][0] - ax * src[i0][0], plan[j0][1] - ay * src[j0][1]);
        ctx.drawImage(sp.cv, 0, 0, sp.W, sp.H); ctx.restore();
        speck = true;
      }
    }
    for (const [x, y, k, done, r] of lay.img) {     // as it should come out: each pulse adds
      if (speck && !done) continue;
      ctx.fillStyle = `rgba(${done ? "32,224,32" : "235,240,255"},${1 - 0.6 ** k})`;
      ctx.beginPath(); ctx.arc(x, y, Math.max(0.5, r * lay.s), 0, 7); ctx.fill();
    }
    ctx.lineWidth = 1;
    for (const [color, pts] of lay.texts) {
      ctx.strokeStyle = color; ctx.beginPath();
      pts.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
      ctx.stroke();
    }
    // The workspace's corners by number.
    ctx.fillStyle = "#7cc4ff";
    for (const [n, [x, y]] of lay.marks) {
      ctx.beginPath(); ctx.arc(x, y, 2.5, 0, 7);
      if ((gridS.data.workspace.corners[n] || {}).auto) { ctx.strokeStyle = "#7cc4ff"; ctx.lineWidth = 1; ctx.stroke(); } else ctx.fill();
      ctx.textAlign = x > W / 2 ? "right" : "left"; ctx.fillText(n, x + (x > W / 2 ? -5 : 5), y + (y > H / 2 ? -4 : 11));
    }
    gridPaint();
  }

  // What follows the stage, in the layout's pixels: the emitter's cell (blue
  // ring), the run's cell (amber), the emitter (cross).
  function gridLive(ctx, lay) {
    const pos = gridS.status && gridS.status.position, gap = Math.min(lay.cw, lay.ch) >= 7 ? 1 : 0;
    const ring = (key, color, d) => {
      if (!/^r\d+c\d+$/.test(key || "")) return;
      const [r, c] = key.slice(1).split("c").map(Number), w = lay.cw - 2 * gap - 2 * d, h = lay.ch - 2 * gap - 2 * d;
      ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.strokeRect(lay.cx(c) - w / 2, lay.cy(r) - h / 2, w, h);
    };
    if (lay.g.rows) ring(gridHere(), "#30c0ff", Math.min(lay.cw, lay.ch) >= 12 ? 2 : 0);
    ring(gridS.cell, "#ffb000", -1);
    if (!pos || !lay.marks.length && !gridS.view3d) return;
    const [x, y] = lay.spot(pos);
    ctx.strokeStyle = "#30c0ff"; ctx.lineWidth = 1.5; ctx.beginPath();
    ctx.moveTo(x - 5, y); ctx.lineTo(x + 5, y); ctx.moveTo(x, y - 5); ctx.lineTo(x, y + 5); ctx.stroke();
  }

  // The isometric view, as matrices from the layout's pixels to the canvas's:
  // columns run right and down, Z is upright, +Y (away from the emitter) goes
  // right and up, all to one scale. A plane seen this way is only a skewed
  // picture of itself, so the 2D layer is the 3D one, skewed. `original` is flat,
  // at the origin's Y; `actual` is the slide: its Y now, and the gaps' tilt.
  function gridIso(lay) {
    const g = gridDef() || lay.g, pos = gridS.status && gridS.status.position, A = Math.cos(Math.PI / 6), B = 0.5;
    const dy = pos && g.origin_steps.y != null ? (pos.y - g.origin_steps.y) * g.um_per_step : 0;
    const span = (g.cols - 1) * g.pitch_x_um, tilted = g.gap_left_um != null && g.gap_right_um != null && span > 0;
    const lean = tilted ? g.gap_right_um - g.gap_left_um : 0;     // the last column's Y against column 0's
    const m = tilted ? lean / span * g.dir_x * lay.g.dir_x : 0, q = dy * lay.s - m * (g.cols ? lay.cx(0) : 0);
    const original = new DOMMatrix([A, B, 0, 1, 0, 0]), actual = new DOMMatrix([A * (1 + m), B * (1 - m), 0, 1, A * q, -B * q]);
    const x0 = lay.bx - 8, x1 = lay.bx + lay.bw + 8, y0 = lay.by - 8, y1 = lay.by + lay.bh + 8, all = [];
    // The emitter stands still in Y: Gap c0 short of the original plane.
    const gap = g.gap_left_um > 0 ? g.gap_left_um : null, back = -((gap || 0) + EMITTER_LONG_UM) * lay.s;
    const behind = new DOMMatrix([A, B, 0, 1, A * back, -B * back]);
    for (const M of [original, actual, behind]) for (const [x, y] of [[x0, y0], [x1, y0], [x1, y1], [x0, y1]])
      all.push(M.transformPoint(new DOMPoint(x, y)));
    const lo = k => Math.min(...all.map(p => p[k])), hi = k => Math.max(...all.map(p => p[k]));
    let k = Math.min((lay.W - 16) / (hi("x") - lo("x")), (lay.H - 46) / (hi("y") - lo("y")), 2);
    let fit = new DOMMatrix([k, 0, 0, k, lay.W / 2 - k * (lo("x") + hi("x")) / 2, 15 + lay.H / 2 - k * (lo("y") + hi("y")) / 2]);
    // ponytail: 3D zooms the drawn layer, so far in it gets soft; 2D redraws at the zoom instead
    if (gridS.zoom) { fit = gridS.zoom.multiply(fit); k *= gridS.zoom.a; }
    const base = fit.multiply(original);
    const surface = x => dy + m * (x - (g.cols ? lay.cx(0) : 0)) / lay.s;      // the slide's Y (µm) at a layout x
    const point = (x, y, yUm) => {                                              // layout x, y and a Y, on the canvas
      const p = base.transformPoint(new DOMPoint(x, y)), d = k * yUm * lay.s;
      return { x: p.x + A * d, y: p.y - B * d };
    };
    return { original: base, actual: fit.multiply(actual), dy, lean, k, gap, surface, point };
  }

  function gridPaint() {
    const cv = $("grid-canvas"), layer = gridS.layer, lay = gridS.layout;
    if (!cv || !layer) return;
    const ctx = cv.getContext("2d"), dpr = window.devicePixelRatio || 1;
    const iso = gridS.iso = gridS.view3d && lay ? gridIso(lay) : null;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, cv.width, cv.height);
    if (!iso) {
      ctx.drawImage(layer, 0, 0);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      if (lay) gridLive(ctx, lay);
      return;
    }
    const on = M => ctx.setTransform(new DOMMatrix([dpr, 0, 0, dpr, 0, 0]).multiply(M));
    const W = lay.W, H = lay.H, g = lay.g;
    // The outlines: the workspace (else the box of everything drawn) and the array.
    const box = lay.wsPx.length ? lay.wsPx : [[lay.bx, lay.by], [lay.bx + lay.bw, lay.by], [lay.bx + lay.bw, lay.by + lay.bh], [lay.bx, lay.by + lay.bh]];
    const X0 = lay.cx(0) - lay.cw / 2, X1 = lay.cx(g.cols - 1) + lay.cw / 2, ya = lay.cy(0), yb = lay.cy(g.rows - 1);
    const Y0 = Math.min(ya, yb) - lay.ch / 2, Y1 = Math.max(ya, yb) + lay.ch / 2;
    const outline = (pts, M) => {
      ctx.beginPath();
      pts.forEach(([x, y], i) => { const p = M.transformPoint(new DOMPoint(x, y)); i ? ctx.lineTo(p.x, p.y) : ctx.moveTo(p.x, p.y); });
      ctx.closePath();
    };
    const flat = () => ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const drawOriginal = () => {
      flat(); ctx.strokeStyle = "#b9a060"; ctx.lineWidth = 1; ctx.setLineDash([4, 4]);
      outline(box, iso.original); ctx.fillStyle = "rgba(220,180,90,0.06)"; ctx.fill(); ctx.stroke();
      if (g.rows) { outline([[X0, Y0], [X1, Y0], [X1, Y1], [X0, Y1]], iso.original); ctx.stroke(); }
      ctx.setLineDash([]);
    };
    const drawActual = () => {
      flat(); outline(box, iso.actual); ctx.fillStyle = "rgba(64,160,255,0.08)"; ctx.fill();
      ctx.strokeStyle = "#4aa0e0"; ctx.lineWidth = 1; ctx.stroke();
      on(iso.actual); ctx.drawImage(layer, 0, 0, W, H); gridLive(ctx, lay);
    };
    if (iso.dy > 0) { drawActual(); drawOriginal(); } else { drawOriginal(); drawActual(); }   // the far one first
    flat();
    ctx.strokeStyle = "rgba(255,255,255,0.18)"; ctx.lineWidth = 1;      // which corner went where
    for (const [x, y] of box) {
      const a = iso.original.transformPoint(new DOMPoint(x, y)), b = iso.actual.transformPoint(new DOMPoint(x, y));
      ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
    }
    const pos = gridS.status && gridS.status.position;
    ctx.font = "10px monospace"; ctx.textAlign = "left";
    if (pos) {
      // The emitter, to scale: a box over the cross, its tip the real distance
      // from the slide. Without Gap c0 that is not known: the tip is on the slide.
      const [x, y] = lay.spot(pos), here = iso.surface(x), tip = iso.gap == null ? here : -iso.gap;
      const far = tip - EMITTER_LONG_UM, w = EMITTER_WIDE_UM / 2 * lay.s, dist = here - tip;
      const a = iso.point(x, y, tip), b = iso.point(x, y, here);
      ctx.strokeStyle = "#ffa040"; ctx.lineWidth = 1; ctx.setLineDash([2, 2]);
      ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke(); ctx.setLineDash([]);
      const face = (color, pts) => {
        ctx.beginPath();
        pts.forEach(([dx, dz, yy], i) => { const p = iso.point(x + dx * w, y + dz * w, yy); i ? ctx.lineTo(p.x, p.y) : ctx.moveTo(p.x, p.y); });
        ctx.closePath(); ctx.fillStyle = color; ctx.fill(); ctx.strokeStyle = "#7a3c00"; ctx.lineWidth = 0.5; ctx.stroke();
      };
      ctx.globalAlpha = iso.gap == null ? 0.45 : 1;
      face("#ffb25c", [[-1, -1, far], [1, -1, far], [1, -1, tip], [-1, -1, tip]]);     // top
      face("#d9741a", [[1, -1, far], [1, 1, far], [1, 1, tip], [1, -1, tip]]);         // side
      face("#f28c28", [[-1, -1, far], [1, -1, far], [1, 1, far], [-1, 1, far]]);       // near end
      ctx.globalAlpha = 1;
      ctx.fillStyle = iso.gap != null && dist <= 0 ? "#ff5050" : "#ffa040";
      ctx.fillText(iso.gap == null ? "emitter: enter Gap c0 for its distance" : `emitter      ${gridUm(dist)} from the slide`, 8, 40);
    }
    ctx.fillStyle = "#d8bc74"; ctx.fillText(`- - original  Y ${(g.origin_steps.y || 0).toFixed(0)} steps`, 8, 14);
    ctx.fillStyle = "#6cbcf4";
    ctx.fillText(`--- actual    Y ${iso.dy > 0 ? "+" : ""}${gridUm(iso.dy)}${iso.lean ? ` · last column ${iso.lean > 0 ? "+" : ""}${gridUm(iso.lean)}` : ""}`, 8, 27);
  }

  // The stage, 30 times a second (it comes with the tracker telemetry). Painted
  // once per screen frame at most, and only when it moved and can be seen.
  function gridStage(s) {
    const st = gridS.status;
    if (!st) return;
    const was = st.position || {};
    if (was.x === s.x && was.y === s.y && was.z === s.z && gridS.cell === s.cell) return;
    st.position = { x: s.x, y: s.y, z: s.z };
    gridS.cell = s.cell;                    // the cell in hand, ahead of the status poll
    if (gridS.painting || $("grid-canvas").offsetParent === null) return;
    gridS.painting = true;
    requestAnimationFrame(() => { gridS.painting = false; gridPaint(); });
  }

  // Manual lists only scripts without variables; Auto lists all, templates as "~ name".
  function gridFillScripts() {
    const sel = $("grid-script-sel"), auto = gridS.mode === "auto";
    const want = sel.dataset.want || sel.value;
    const list = gridS.scripts.filter(s => auto || !(s.vars || []).length);
    sel.innerHTML = `<option value="">${auto && gridS.design === "trigger" ? "No script (move only)" : "Choose script…"}</option>` + list.map(s =>
      `<option value="${s.name}">${(s.vars || []).length ? "~ " : ""}${s.name}</option>`).join("");
    sel.value = list.some(s => s.name === want) ? want : "";
    gridRenderVars();
  }

  async function gridRefreshScripts() {
    if (!gridReady) return;
    try { gridS.scripts = (await api("GET", "/api/scripts")).scripts; } catch (e) { return; }
    gridFillScripts();
  }

  // One row per variable of the chosen script, plus the slide distance.
  // ── Y, in microns or as a field ──
  // Microns and kV/cm keep their own values, so switching never reads one as the other.
  const gridYName = () => gridS.yUnit === "kv" ? GRID_E : GRID_Y;
  const gridField = () => gridS.yUnit === "kv" ? { kv: gridS.kv } : null;

  // The Y row as start, per column, per row. A range is spread over the grid's
  // columns, its rows, or every cell (row by row).
  function gridYRamp() {
    const q = gridS.ramps[gridYName()] || {}, g = gridDef();
    if (!q.range) return { base: q.base || 0, d_col: q.d_col || 0, d_row: q.d_row || 0 };
    const cols = g ? g.cols : 1, rows = g ? g.rows : 1, over = q.over || "cols", from = q.from || 0;
    const n = over === "cols" ? cols : over === "rows" ? rows : rows * cols, step = n > 1 ? ((q.to || 0) - from) / (n - 1) : 0;
    return { base: from, d_col: over === "rows" ? 0 : step, d_row: over === "rows" ? step : over === "cells" ? step * cols : 0 };
  }

  // E = kV / (Gap c0 + Y), as field_y_um in gridarray.py. Null: something is missing.
  function gridFieldY(e) {
    const gap = (gridDef() || {}).gap_left_um;
    return gridS.kv > 0 && gap > 0 && e > 0 ? gridS.kv * 1e4 / e - gap : null;
  }

  function gridYAt(r, c) {
    const q = gridYRamp(), v = q.base + q.d_col * c + q.d_row * r;
    return gridS.yUnit === "kv" ? { e: v, y: gridFieldY(v) } : { e: null, y: v };
  }

  const gridYText = (e, y) => (e == null ? "" : ` · ${+e.toFixed(2)} kV/cm`) + ` · Y ${y == null ? "not set" : gridUm(y)}`;

  // Under the switch: what is missing, or the distances the fields come to.
  function gridYHint() {
    const g = gridDef(), lhs = gridS.design === "lhs", q = gridS.lhsVars[GRID_E] || {};
    const gap = (g || {}).gap_left_um, es = lhs ? (q.vary ? [q.min, q.max] : [q.min || 0])
      : g ? [[0, 0], [0, g.cols - 1], [g.rows - 1, 0], [g.rows - 1, g.cols - 1]].map(([r, c]) => gridYAt(r, c).e) : [];
    let text = "", cls = "";
    if (gridS.yUnit === "kv") {
      text = !(gridS.kv > 0) ? "enter the kV" : !(gap > 0) ? "enter Gap c0, then Apply grid" : es.some(e => !(e > 0)) ? "kV/cm must be above 0 in every cell" : "";
      cls = text ? "err" : "ok";
      if (!text && es.length) {
        const ys = es.map(gridFieldY), lo = Math.min(...ys), hi = Math.max(...ys);
        text = `distance ${gridUm(lo + gap)} to ${gridUm(hi + gap)} · Y ${gridUm(lo)} to ${gridUm(hi)}`;
      }
    }
    for (const el of document.querySelectorAll(".grid-y-hint")) setMsg(el, text, `grid-y-hint ${cls}`);
  }

  // The row above Y: microns or kV/cm, the kV, and (not for LHS) steps or a range.
  function gridYSwitch(body, lhs) {
    const tr = document.createElement("tr"), td = document.createElement("td"), row = document.createElement("div");
    tr.className = "grid-y"; td.colSpan = 4; row.className = "grid-row";
    const q = gridS.ramps[gridYName()] = gridS.ramps[gridYName()] || { base: 0, d_col: 0, d_row: 0 };
    const seg = (id, options, value, title, pick) => {
      const box = document.createElement("span");
      box.className = "grid-tabs"; box.title = title; box.dataset.seg = id;
      for (const [v, text] of options) {
        const b = document.createElement("button");
        b.className = "btn btn-sm" + (v === value ? " active" : ""); b.textContent = text; b.dataset.v = v;
        b.addEventListener("click", () => { pick(v); gridS.plan = null; gridPersist(); gridRenderVars(); gridRenderDetail(); });
        box.appendChild(b);
      }
      row.appendChild(box);
    };
    seg("unit", [["um", "µm"], ["kv", "kV/cm"]], gridS.yUnit,
      "Set Y as a distance, or as an estimated field: kV / (Gap c0 + Y)", v => { gridS.yUnit = v; });
    if (gridS.yUnit === "kv") {
      const label = document.createElement("label"), inp = document.createElement("input");
      label.title = "The voltage you have set on the supply. The app does not control it.";
      inp.type = "number"; inp.min = 0; inp.step = "any"; inp.value = gridS.kv || ""; inp.placeholder = "required"; inp.className = "grid-kv";
      inp.addEventListener("input", () => { gridS.kv = Number(inp.value) || 0; gridS.plan = null; gridPersist(); gridYHint(); gridLhsMsg(); gridRenderDetail(); });
      label.append("kV", inp); row.appendChild(label);
    }
    if (!lhs) seg("fill", [["steps", "Steps"], ["range", "Range"]], q.range ? "range" : "steps",
      "Steps: a start, plus so much per column and row. Range: from one value to another, spread over the grid.", v => { q.range = v === "range"; });
    const hint = document.createElement("div");
    hint.className = "grid-y-hint msg";
    td.append(row, hint); tr.appendChild(td); body.appendChild(tr);
  }

  function gridRenderVars() {
    const body = $("grid-vars");
    body.textContent = "";
    for (const name of [...gridScriptVars(), gridYName()]) {
      if (name === gridYName()) gridYSwitch(body, false);
      const ramp = gridS.ramps[name] = gridS.ramps[name] || { base: 0, d_col: 0, d_row: 0 };
      const tr = document.createElement("tr");
      const th = document.createElement("td");
      th.textContent = gridLabel(name);
      if (name === GRID_Y) th.title = "Slide distance, from the origin's Y. Negative is closer.";
      if (name === GRID_E) th.title = "Estimated field. Higher is closer.";
      tr.appendChild(th);
      for (const k of ramp.range ? ["from", "to"] : ["base", "d_col", "d_row"]) {
        const td = document.createElement("td"), inp = document.createElement("input");
        inp.type = "number"; inp.step = "any"; inp.value = ramp[k] ?? "";
        if (ramp.range) inp.placeholder = k;
        inp.setAttribute("aria-label", `${name} ${k}`);
        inp.addEventListener("input", () => {
          ramp[k] = Number(inp.value) || 0;
          gridS.plan = null; gridPersist(); gridYHint(); gridRenderDetail();
        });
        td.appendChild(inp); tr.appendChild(td);
      }
      if (ramp.range) {
        const td = document.createElement("td"), sel = document.createElement("select");
        sel.title = "What the range is spread over";
        for (const [v, text] of [["cols", "columns"], ["rows", "rows"], ["cells", "all cells"]]) sel.add(new Option(text, v));
        sel.value = ramp.over || "cols"; sel.className = "grid-over";
        sel.addEventListener("change", () => { ramp.over = sel.value; gridS.plan = null; gridPersist(); gridYHint(); gridRenderDetail(); });
        td.appendChild(sel); tr.appendChild(td);
      }
      body.appendChild(tr);
    }
    gridNpvRows(body, 3);
    gridRenderLhs(); gridYHint();
  }

  // The script's non-programmable values, read-only: they are changed in the script.
  function gridNpvRows(body, span) {
    for (const [name, v] of Object.entries(gridScriptNpv())) {
      const tr = document.createElement("tr");
      tr.className = "npv";
      tr.title = "Non-programmable: set by hand on the rig. Recorded with every cell; change it in the script.";
      const a = document.createElement("td"), b = document.createElement("td");
      a.textContent = name; b.colSpan = span; b.textContent = `${v} (set by hand)`;
      tr.append(a, b); body.appendChild(tr);
    }
  }

  // LHS: per variable, vary it over Min..Max or hold it at Min.
  function gridRenderLhs() {
    const body = $("grid-lhs-vars");
    body.textContent = "";
    for (const name of [...gridScriptVars(), gridYName()]) {
      if (name === gridYName()) gridYSwitch(body, true);
      const q = gridS.lhsVars[name] = gridS.lhsVars[name] || { vary: false, min: 0, max: 0 };
      const tr = document.createElement("tr"), th = document.createElement("td");
      th.textContent = gridLabel(name);
      tr.appendChild(th);
      const box = document.createElement("input");
      box.type = "checkbox"; box.checked = !!q.vary; box.setAttribute("aria-label", `vary ${name}`);
      const cells = [box];
      for (const k of ["min", "max"]) {
        const inp = document.createElement("input");
        inp.type = "number"; inp.step = "any"; inp.value = q[k]; inp.disabled = k === "max" && !q.vary;
        inp.setAttribute("aria-label", `${name} ${k}`);
        inp.addEventListener("input", () => { q[k] = Number(inp.value) || 0; gridLhsChanged(); });
        cells.push(inp);
      }
      box.addEventListener("change", () => { q.vary = box.checked; cells[2].disabled = !q.vary; gridLhsChanged(); });
      for (const el of cells) { const td = document.createElement("td"); td.appendChild(el); tr.appendChild(td); }
      body.appendChild(tr);
    }
    gridNpvRows(body, 3);
    gridLhsMsg();
  }

  function gridLhsChanged() { gridS.plan = null; gridPersist(); gridLhsMsg(); gridYHint(); gridRenderDetail(); }

  function gridLhsRequest() {
    const pick = name => gridS.lhsVars[name] || { vary: false, min: 0, max: 0 };
    return { vars: Object.fromEntries(gridScriptVars().map(n => [n, pick(n)])), y_um: pick(gridYName()),
      replicates: gridNum("grid-lhs-reps") || 1, seed: gridNum("grid-lhs-seed") };
  }

  // The generated design, only while the selection, script and settings it was made from still hold.
  const gridLhsSig = () => JSON.stringify([[...gridS.sel].sort(), $("grid-script-sel").value, gridLhsRequest(),
    gridField(), gridField() && (gridDef() || {}).gap_left_um]);
  const gridLhsCurrent = () => gridS.lhs && gridS.lhs.sig === gridLhsSig() ? gridS.lhs.d : null;

  function gridLhsMsg() {
    const d = gridLhsCurrent(), el = $("grid-lhs-msg");
    if (!d) { el.textContent = gridS.lhs ? "Changed since Generate: generate again" : ""; return; }
    el.textContent = `${d.n_points} points × ${d.replicates} = ${Object.keys(d.assign).length} cells`
      + ` · varies ${d.varied.map(n => n === "y_um" ? "Y" : n === "field_kv_cm" ? "kV/cm" : n).join(", ")} · seed ${d.seed}`
      + (d.unused.length ? ` · ${d.unused.length} selected cell(s) left out` : "");
  }

  async function gridLhsGenerate() {
    const req = gridAutoRequest();
    if (!req.script) return toast("Choose a script first", "err");
    if (!req.cells.length) return toast("Select the cells to spread it over first", "err");
    try {
      const d = await api("POST", "/api/oneoffs/grid/lhs", req);
      $("grid-lhs-seed").value = d.seed;
      gridS.lhs = { sig: gridLhsSig(), d };
      gridS.plan = null; gridPersist();
    } catch (e) { gridS.lhs = null; setMsg($("grid-lhs-msg"), e.message, "err"); return; }
    gridLhsMsg(); gridDraw(); gridRenderDetail();
  }

  // The trackers there are now. The chosen one stays chosen while it is missing.
  function gridFillTrackers() {
    const sel = $("grid-t-tracker"), names = trackersCache.map(t => t.name), sig = JSON.stringify(names);
    if (sel.dataset.sig === sig) return;
    sel.dataset.sig = sig;
    sel.textContent = "";
    for (const n of ["", ...names]) sel.add(new Option(n || "Choose tracker…", n));
    sel.value = names.includes(sel.dataset.want) ? sel.dataset.want : "";
  }

  const gridMs = v => v == null ? "–" : `${+v.toFixed(0)} ms`;
  const gridTrigText = t => `react ${gridMs(t.react_ms)} · travel ${gridMs(t.travel_ms)} · plug ${gridMs(t.plug_ms)} · spare ${t.spare_ms > 0 ? "+" : ""}${gridMs(t.spare_ms)}`;

  // Is the stage quick enough? The last move's times, and the worst so far.
  function gridTrigMsg() {
    const t = gridS.status && gridS.status.trigger, el = $("grid-t-msg");
    if (!t) return setMsg(el, "");
    const parts = [t.last ? gridTrigText(t.last) : t.waiting ? "waiting for the first plug" : ""];
    if (t.worst_spare_ms != null) parts.push(`worst ${t.worst_spare_ms > 0 ? "+" : ""}${gridMs(t.worst_spare_ms)}`);
    if (t.missed) parts.push(`${t.missed} missed`);
    setMsg(el, parts.filter(Boolean).join(" · "), t.missed || t.worst_spare_ms < 0 ? "err" : "ok");
  }

  function gridSetDesign(design) {
    gridS.design = design;
    for (const b of $("grid-design").querySelectorAll("button")) b.classList.toggle("active", b.dataset.design === design);
    $("grid-ramp").hidden = design === "lhs";         // a trigger run's values are a ramp's
    $("grid-lhs").hidden = design !== "lhs";
    $("grid-trigger").hidden = design !== "trigger";
    $("grid-auto").classList.toggle("triggered", design === "trigger");
    gridFillScripts(); gridFillTrackers(); gridSyncButtons();
    gridS.plan = null; gridLhsMsg(); gridDraw(); gridRenderDetail(); gridDumpPlan();
  }

  function gridRamp(name, r, c) {
    const q = gridS.ramps[name] || { base: 0, d_col: 0, d_row: 0 };
    return q.base + q.d_col * c + q.d_row * r;
  }

  function gridSetMode(mode) {
    gridS.mode = mode;
    for (const b of $("grid-mode").querySelectorAll("button")) b.classList.toggle("active", b.dataset.mode === mode);
    $("grid-auto").hidden = mode !== "auto";
    if (mode !== "auto") gridSetSelecting(false);
    gridFillScripts(); gridSyncButtons(); gridDraw(); gridRenderDetail(); gridDumpPlan();
  }

  function gridSetSelecting(on) {
    gridS.selecting = on;
    $("btn-grid-select").classList.toggle("active", on);
    $("grid-canvas").classList.toggle("selecting", on);
  }

  function gridSelCount() {
    $("grid-sel-count").textContent = gridS.sel.size ? `${gridS.sel.size} selected` : "";
    gridLhsMsg(); gridDumpPlan();
  }

  function gridWaitSummary() {
    const w = Object.fromEntries(Object.entries(GRID_WAITS).map(([k, id]) => [k, gridNum(id) || 0]));
    const rowsFirst = $("grid-order").value === "rows", serp = $("grid-serp").checked;
    const along = w.cell + (rowsFirst ? w.col : w.row);
    const turn = w.cell + (rowsFirst ? w.row : w.col) + (serp ? 0 : (rowsFirst ? w.col : w.row));
    $("grid-wait-sum").textContent =
      `${along} ms between cells, ${turn} ms at the end of a ${rowsFirst ? "row" : "column"}`
      + (w.settle ? `, ${w.settle} ms settle on arrival` : "");
  }

  function gridRecordRequest() { return { fps: +els.recFps.value || 30 }; }

  function gridAutoRequest() {
    const vars = {};
    for (const name of gridScriptVars()) vars[name] = gridS.ramps[name] || {};
    return { cells: [...gridS.sel], script: $("grid-script-sel").value, vars, y_um: gridYRamp(), field: gridField(),
      order: { first: $("grid-order").value, serpentine: $("grid-serp").checked },
      waits_ms: Object.fromEntries(Object.entries(GRID_WAITS).map(([k, id]) => [k, gridNum(id) || 0])),
      stage: { speed: gridNum("grid-speed"), accel: gridNum("grid-accel") },
      split: $("grid-split").checked && $("grid-record").checked, save: $("grid-record").checked, record: gridRecordRequest(),
      design: gridS.design, lhs: gridLhsRequest(),
      trigger: { tracker: $("grid-t-tracker").value, edge: $("grid-t-edge").value, delay_ms: gridNum("grid-t-delay"),
        min_gap_ms: gridNum("grid-t-gap"), keep_pumps: $("grid-t-keep").checked },
      dumps: gridS.design === "trigger" && $("grid-t-dumps").checked, markers: { offset_um: gridNum("grid-m-offset") } };
  }

  // The start and end points, drawn for Go to start / end. Only a trigger run,
  // where the flow never stops, goes there itself (Start & end at markers).
  const gridDumpsShown = () => gridS.mode === "auto" && (gridS.design !== "trigger" || $("grid-t-dumps").checked);
  let gridDumpTimer = null;
  function gridDumpPlan() {
    clearTimeout(gridDumpTimer);
    gridDumpTimer = setTimeout(async () => {
      if (gridS.status && gridS.status.busy) return;     // the run's own are fixed
      const req = gridAutoRequest(), el = $("grid-t-dump-msg");
      let msg = "", kind = "ok";
      if (!gridDumpsShown() || !req.cells.length || !gridDef()) gridS.dumps = null;
      else try {
        gridS.dumps = await api("POST", "/api/oneoffs/grid/dumps", req);
        const d = gridS.dumps;
        msg = `start: marker ${d.start.corner.toUpperCase()} · end: marker ${d.end.corner.toUpperCase()}`;
      } catch (e) { gridS.dumps = null; msg = e.message; kind = "err"; }
      setMsg(el, msg, kind);
      gridDraw();
    }, 200);
  }

  async function gridGoDump(which) {
    const req = gridAutoRequest();
    if (!req.cells.length) return toast("Select the cells to run on first", "err");
    try { await api("POST", "/api/oneoffs/grid/dump", { ...req, which }); } catch (e) { toast(e.message, "err"); }
    gridPoll();
  }

  // The auto run a cell last belonged to: its outline lights on hover.
  function gridLastAuto(key) {
    const run = [...gridRuns(key)].reverse().find(r => r.mode === "auto");
    return run ? run.run_id : null;
  }

  function gridShowHover(hit) {
    const g = gridDef(), el = $("grid-hover");
    const same = (a, b) => (a && a.key) === (b && b.key) && (a && a.row) === (b && b.row)
      && (a && a.col) === (b && b.col) && (a && a.marker) === (b && b.marker);
    if (!same(gridS.hover, hit)) { gridS.hover = hit; gridDraw(); }
    if (!g || !hit || hit.key == null) { el.textContent = ""; return; }
    let text = `r${hit.row} c${hit.col} · X ${gridUm(hit.col * g.pitch_x_um)} · Z ${gridUm(hit.row * g.pitch_z_um)}`;
    const ran = gridLastAuto(hit.key);
    if (ran) text = `${ran.replace(/^run_\d{8}-(\d\d)(\d\d)(\d\d)_auto$/, "run $1:$2:$3")} · ${text}`;
    if (gridS.mode === "auto" && gridS.design === "lhs") {
      const d = gridLhsCurrent(), at = d && d.assign[hit.key];
      if (at) {
        const pt = d.points[at[0]];
        text += ` · point ${at[0] + 1} rep ${at[1] + 1}${gridYText(pt.field_kv_cm, pt.y_um)}`;
        for (const [name, v] of Object.entries(pt.vars)) text += ` · ${name} = ${gridFmt(v)}`;
      } else if (d) text += " · not in the design";
    } else if (gridS.mode === "auto") {
      const at = gridYAt(hit.row, hit.col);
      text += gridYText(at.e, at.y);
      for (const name of gridScriptVars()) text += ` · ${name} = ${+gridRamp(name, hit.row, hit.col).toFixed(4)}`;
    }
    el.textContent = text;
  }

  // Select: a click toggles; a drag adds (or, started on a selected cell,
  // removes) the rectangle; a line number toggles its whole line. Cells that
  // already have a run are skipped by drags and lines; a click on one asks.
  // What a click (or a drag from `from`) here would do: { keys, add }. Shared by
  // the hover preview and the click, so the preview is what happens.
  function gridSelTargets(hit, from) {
    const g = gridDef();
    if (!g || !hit) return null;
    if (hit.key != null && from && from.key != null && from.key !== hit.key) {
      const add = !gridS.sel.has(from.key) || gridDone(from.key), keys = [];
      for (let r = Math.min(from.row, hit.row); r <= Math.max(from.row, hit.row); r++)
        for (let c = Math.min(from.col, hit.col); c <= Math.max(from.col, hit.col); c++)
          if (!add || !gridDone(gridKey(r, c))) keys.push(gridKey(r, c));
      return { keys, add };
    }
    if (hit.key != null) return { keys: [hit.key], add: !gridS.sel.has(hit.key) };
    if (hit.row == null && hit.col == null) return null;
    const keys = [];
    for (let r = 0; r < g.rows; r++) for (let c = 0; c < g.cols; c++)
      if ((hit.row == null || hit.row === r) && (hit.col == null || hit.col === c) && !gridDone(gridKey(r, c)))
        keys.push(gridKey(r, c));
    return { keys, add: !keys.every(k => gridS.sel.has(k)) };
  }

  async function gridSelectHit(hit, from) {
    const t = gridSelTargets(hit, from);
    if (!t) return;
    // A single cell that has been run asks first; drags and lines skip those.
    const single = hit.key != null && t.keys.length === 1 && t.keys[0] === hit.key && !(from && from.key !== hit.key);
    if (single && t.add && gridDone(hit.key) && !await askConfirm({ title: "Select a cell that already has a run?",
      body: `${hit.key} has been run. Another run there is added to its record; nothing is overwritten.`,
      okLabel: "Select it" })) return;
    for (const k of t.keys) t.add ? gridS.sel.add(k) : gridS.sel.delete(k);
    gridS.lastToggle = single ? { key: hit.key, add: t.add, at: performance.now() } : null;
    gridSelCount(); gridDraw();
  }

  // perf_counter restarts with the server, so each run carries the pair that
  // turns its t_ns into a clock time.
  function gridClock(run, t_ns) {
    if (t_ns == null || !run.clock) return "";
    const d = new Date((run.clock.unix_time + (t_ns - run.clock.perf_counter_ns) / 1e9) * 1000);
    const p = (n, w = 2) => String(n).padStart(w, "0");
    return `${d.getHours()}:${p(d.getMinutes())}:${p(d.getSeconds())}.${p(d.getMilliseconds(), 3)}`;
  }

  function gridStepsTable(steps, run) {
    const wrap = document.createElement("div");
    wrap.className = "grid-steps-wrap" + (run ? "" : " grid-planned");
    const cell = v => (v == null || v === "" ? "--" : typeof v === "number" ? +v.toFixed(4) : v);
    wrap.innerHTML = `<table class="grid-steps"><thead><tr><th>time</th><th>cmd</th><th>target</th><th>value</th></tr></thead><tbody></tbody></table>`;
    const body = wrap.querySelector("tbody");
    for (const s of steps) {
      const tr = document.createElement("tr");
      if (s.source) { tr.className = "own"; tr.title = s.source === "stop" ? "Issued by Stop" : "Issued by the run, not the script"; }
      if (s.sent === false) tr.title = "Not sent: the hardware is absent or refused it";
      for (const v of [run ? gridClock(run, s.t_ns) : "", s.cmd + (s.sent === false ? " *" : ""), cell(s.target), cell(s.value)]) {
        const td = document.createElement("td"); td.textContent = v; tr.appendChild(td);
      }
      body.appendChild(tr);
    }
    return wrap;
  }

  function gridLoadAuto(runId) {
    const e = (gridS.data.auto_runs || []).find(a => a.id === runId);
    if (!e) return toast("That run's settings are not in this file", "err");
    $("grid-script-sel").dataset.want = e.script;
    if (e.design === "lhs") {
      const l = e.lhs;
      gridS.lhsVars = { ...gridS.lhsVars, ...structuredClone(l.vars), [e.field ? GRID_E : GRID_Y]: structuredClone(e.field ? l.field_kv_cm : l.y_um) };
      $("grid-lhs-reps").value = l.replicates; $("grid-lhs-seed").value = l.seed;
      gridS.sel = new Set(e.cells.filter(k => !gridDone(k))); gridSelCount();
    } else gridS.ramps = { ...gridS.ramps, ...structuredClone(e.vars || {}), [e.field ? GRID_E : GRID_Y]: structuredClone(e.field ? e.field.ramp : e.y_um) };
    gridS.yUnit = e.field ? "kv" : "um";
    if (e.field) gridS.kv = e.field.kv;
    if (e.trigger) {
      for (const [k, id] of Object.entries(GRID_TRIGGER)) $(id).value = e.trigger[k];
      $("grid-t-tracker").dataset.want = e.trigger.tracker; $("grid-t-tracker").dataset.sig = "";
      $("grid-t-keep").checked = e.trigger.keep_pumps;
    }
    gridSetDesign(e.design || "ramp");
    for (const [k, id] of Object.entries(GRID_WAITS)) $(id).value = e.waits_ms[k];
    $("grid-order").value = e.order.first; $("grid-serp").checked = !!e.order.serpentine;
    $("grid-speed").value = e.stage.speed ?? ""; $("grid-accel").value = e.stage.accel ?? "";
    $("grid-split").checked = !!e.split_recording;
    gridS.plan = null;
    gridSetMode("auto"); gridWaitSummary(); gridPersist();
    toast(`Loaded the settings of ${e.id}`, "ok");
  }

  function gridRunBlock(run) {
    const div = document.createElement("div");
    div.className = "grid-run";
    const head = document.createElement("div");
    head.className = "grid-run-head";
    const tag = (text, cls) => { const s = document.createElement("span"); s.className = "tag " + (cls || ""); s.textContent = text; return s; };
    head.append(tag(run.mode), document.createTextNode(run.script || ""),
      document.createTextNode(gridClock(run, run.t_start_ns)), tag(run.status, run.status));
    const vars = Object.entries(run.vars || {});
    if (run.field_kv_cm != null) head.append(document.createTextNode(`${+run.field_kv_cm.toFixed(2)} kV/cm at ${run.kv} kV`));
    if (run.trigger) head.append(document.createTextNode(gridTrigText(run.trigger)));
    if (run.lhs_point != null) head.append(tag(`LHS ${run.lhs_point + 1}.${run.replicate + 1}`));
    if (vars.length) head.append(document.createTextNode(vars.map(([k, v]) => `${k} = ${gridFmt(v)}`).join(", ")));
    if (run.clip) head.append(tag(run.clip_state === "done" ? "clip saved" : `clip ${run.clip_state || ""}`), document.createTextNode(run.clip));
    if (run.lossy) head.append(tag(`${run.frames_dropped} frames dropped`, "lossy"));
    if (run.error) head.append(document.createTextNode(run.error));
    const b = document.createElement("button");
    b.className = "btn btn-sm";
    if (run.mode === "auto") {
      b.textContent = "Load auto settings"; b.title = "Fill the automatic fields with what this run used";
      b.addEventListener("click", () => gridLoadAuto(run.run_id));
    } else {
      b.textContent = "Load script"; b.title = "Select this run's script";
      b.addEventListener("click", () => { $("grid-script-sel").dataset.want = run.script; gridSetMode("manual"); gridPersist(); });
    }
    head.append(b);
    div.append(head, gridStepsTable(run.steps || [], run));
    return div;
  }

  async function gridFetchPlan(key) {
    const req = gridAutoRequest();
    if (!req.script && req.design !== "trigger") return;
    try {
      const p = await api("POST", "/api/oneoffs/grid/plan", { ...req, cell: key });
      if (gridS.detail === key) { gridS.plan = p; gridRenderDetail(); }
    } catch (e) { if (gridS.detail === key) { gridS.plan = { cell: key, error: e.message }; gridRenderDetail(); } }
  }

  // The Y (µm from the origin) automatic mode has planned at a cell; null when
  // none is set (manual mode, or the Y row left at 0), so Y is left alone.
  function gridPlannedY(key) {
    if (gridS.mode !== "auto") return null;
    if (gridS.design === "lhs") {
      const q = gridS.lhsVars[gridYName()] || {}, d = gridLhsCurrent(), hit = d && d.assign[key];
      return hit && (q.vary || q.min) ? d.points[hit[0]].y_um : null;
    }
    const q = gridYRamp(), [r, c] = key.slice(1).split("c").map(Number);
    return q.base || q.d_col || q.d_row ? gridYAt(r, c).y : null;
  }

  async function gridMoveTo(key) {
    try { await api("POST", "/api/oneoffs/grid/move", { cell: key, y_um: gridPlannedY(key) }); } catch (e) { toast(e.message, "err"); }
    gridPoll();
  }

  // The line under Apply grid: the clicked cell, and the button that goes there.
  function gridMoveRow() {
    const g = gridDef(), key = gridS.detail, cell = !!g && !!key && !key.startsWith("marker_");
    $("btn-grid-move").disabled = !cell || !!(gridS.status && gridS.status.busy);
    if (!cell) { $("grid-move-cell").textContent = "click a cell"; return; }
    const [r, c] = key.slice(1).split("c").map(Number);
    const y = gridPlannedY(key);
    $("grid-move-cell").textContent = `Row ${r}, column ${c} · X ${gridUm(c * g.pitch_x_um)} · Z ${gridUm(r * g.pitch_z_um)}${y == null ? "" : ` · Y ${gridUm(y)}`}`;
  }

  function gridRenderDetail() {
    const box = $("grid-detail"), g = gridDef(), key = gridS.detail;
    if (!box) return;
    gridMoveRow();
    box.textContent = "";
    box.hidden = true;        // shown below only when it has something to show
    if (!g || !key) return;
    if (key.startsWith("marker_")) {
      const head = document.createElement("div");
      head.className = "grid-row";
      const h = document.createElement("h4");
      head.appendChild(h);
      box.hidden = false;
      const name = key.slice(7), rec = ((gridS.data.markers || {}).corners || {})[name];
      h.textContent = `Marker ${name.toUpperCase()}` + (rec ? ` · ${rec.status}` : " · not sprayed");
      if (rec && rec.done) {
        const b = document.createElement("button");
        b.className = "btn btn-sm"; b.textContent = "Respray";
        b.addEventListener("click", () => gridMarkers([name]));
        head.appendChild(b);
      }
      box.appendChild(head);
      if (rec) box.appendChild(gridStepsTable(rec.steps || [], rec));
      return;
    }
    const runs = gridRuns(key);
    for (const run of [...runs].reverse()) box.appendChild(gridRunBlock(run));
    box.hidden = !runs.length;
    // In automatic mode, what WILL happen here, greyed.
    if (gridS.mode === "auto" && ($("grid-script-sel").value || gridS.design === "trigger" && $("grid-t-tracker").value)
        && !(gridS.design === "lhs" && !(gridLhsCurrent() || {assign: {}}).assign[key])) {
      const p = gridS.plan && gridS.plan.cell === key ? gridS.plan : null;
      if (!p) { gridFetchPlan(key); return; }
      box.hidden = false;
      const note = document.createElement("div");
      note.className = "subtle grid-planned";
      note.textContent = p.error ? `Cannot run here: ${p.error}`
        : `Planned` + (p.lhs_point != null ? ` · LHS point ${p.lhs_point + 1} rep ${p.replicate + 1}` : "")
          + gridYText(p.field_kv_cm, p.y_um) + (p.tilt_um ? ` (${p.tilt_um > 0 ? "+" : ""}${gridUm(p.tilt_um)} tilt)` : "") + Object.entries(p.vars).map(([k, v]) => ` · ${k} = ${gridFmt(v)}`).join("");
      box.appendChild(note);
      if (!p.error) box.appendChild(gridStepsTable(p.steps, null));
    }
  }

  function gridSyncButtons() {
    const s = gridS.status || {}, busy = !!s.busy, auto = gridS.mode === "auto";
    const run = $("btn-grid-run");
    run.textContent = busy && s.job !== "markers" ? "Stop" : !$("grid-record").checked ? (auto ? "Start Test" : "Run Test")
      : auto ? (gridS.design === "trigger" ? "Start" : "Start Scripts") : "Run Script";
    $("grid-split").disabled = !$("grid-record").checked;
    run.classList.toggle("btn-go", !busy); run.classList.toggle("btn-stop", busy && s.job !== "markers");
    run.disabled = busy && s.job === "markers";
    const mk = $("btn-grid-markers");
    mk.textContent = busy && s.job === "markers" ? "Stop" : "Spray markers";
    mk.disabled = busy && s.job !== "markers";
    const tx = $("btn-grid-text");
    tx.textContent = busy ? "Stop" : "Spray text"; tx.classList.toggle("btn-stop", busy);
    const im = $("btn-grid-image");
    im.textContent = busy ? "Stop" : "Spray image"; im.classList.toggle("btn-stop", busy);
    const ir = $("btn-grid-i-resume"), rs = s.image_resume;
    ir.hidden = !rs;
    if (rs) ir.textContent = `Resume ${rs.done}/${rs.spots}`;
    gridTextMsg(); gridImageMsg();
    for (const id of ["btn-grid-origin", "btn-grid-apply", "btn-grid-reset", "btn-grid-arrays", "btn-grid-go-start", "btn-grid-go-end"])
      $(id).disabled = busy;
    for (const b of [...$("grid-ws").querySelectorAll("button"), ...$("grid-arrays").querySelectorAll("button")]) b.disabled = busy;
    $("btn-grid-ws-clear").disabled = busy;
    gridMoveRow(); gridTrigMsg();
    const arr = gridS.data && gridS.data.arrays;
    const where = (arr ? ` · array ${arr.active + 1}` : "") + (s.cell ? ` · ${s.cell.replace("marker_", "marker ")
      .replace(/^(start|end)_([a-d])$/, (m, w, c) => `${w} point (marker ${c.toUpperCase()})`)}` : "");
    setMsg($("grid-status"), s.error ? s.error
      : busy ? `${s.job}${where}${s.total > 1 ? ` · ${s.done}/${s.total}` : ""}` : "", s.error ? "err" : "ok");
  }

  async function gridPoll() {
    const visible = document.querySelector('.mini-pane[data-pane="oneoffs"]')?.classList.contains("active");
    if (!gridReady || (!visible && !(gridS.status && gridS.status.busy))) return;
    let s;
    try { s = await api("GET", "/api/oneoffs/grid/status"); } catch (e) { return; }
    const moved = !gridS.status || gridS.status.cell !== s.cell || gridS.status.busy !== s.busy;
    const at = JSON.stringify((gridS.status || {}).position);
    gridS.status = s;
    gridFillTrackers();
    if (s.rev !== gridS.rev) {
      try { gridApply(await api("GET", "/api/oneoffs/grid/data")); } catch (e) { /* next tick */ }
    } else if (moved) gridDraw();           // a marker being sprayed changes colour
    else if (at !== JSON.stringify(s.position)) gridPaint();
    gridSyncButtons();
  }

  async function gridRun() {
    try {
      if (gridS.status && gridS.status.busy) await api("POST", "/api/oneoffs/grid/stop");
      else if (gridS.mode === "auto") {
        const req = gridAutoRequest();
        if (req.design === "trigger" ? !req.trigger.tracker : !req.script)
          return toast(req.design === "trigger" ? "Choose the tracker that triggers the move" : "Choose a script first", "err");
        if (!req.cells.length) return toast("Select the cells to run on first", "err");
        if (req.design === "lhs" && !gridLhsCurrent()) return toast("Generate the LHS design for this selection first", "err");
        const r = await gridAsk(confirm_rerun => api("POST", "/api/oneoffs/grid/auto/start",
          { ...req, confirm_rerun }), "Start anyway?");
        if (r && req.save) { gridS.sel.clear(); gridSelCount(); gridSetSelecting(false); }   // a test is often run again
      } else {
        const script = $("grid-script-sel").value, cell = gridS.detail;
        if (!cell || cell.startsWith("marker_")) return toast("Click a cell first", "err");
        if (!script) return toast("Choose a script first", "err");
        await gridAsk(confirm_rerun => api("POST", "/api/oneoffs/grid/run",
          { cell, script, split: $("grid-split").checked && $("grid-record").checked, save: $("grid-record").checked, record: gridRecordRequest(), confirm_rerun }),
          "Run again in this cell?");
      }
    } catch (e) { toast(e.message.replace(/^BUSY: /, ""), "err"); }
    gridPoll();
  }

  async function gridMarkers(corners) {
    const settings = Object.fromEntries(Object.entries(GRID_MARKERS).map(([k, id]) => [k, gridNum(id)]));
    try {
      if (gridS.status && gridS.status.busy) await api("POST", "/api/oneoffs/grid/stop");
      else await gridAsk(confirm_rerun => api("POST", "/api/oneoffs/grid/markers/start",
        { settings, corners, confirm_rerun }), "Spray anyway?");
    } catch (e) { toast(e.message.replace(/^BUSY: /, ""), "err"); }
    gridPoll();
  }

  // Stage tab: microns per motor step, the one number that turns the grid's
  // microns into moves.
  async function loadStageCal() {
    const inp = $("stage-um-step");
    if (!inp) return;
    // The µm view of the stage pane is drawn from this number: redraw on change.
    const use = v => {
      inp.value = v;
      if (v === stageUps) return;
      stageUps = v;
      if (stageUnit === "um") { stageBuilt = false; if (stageLast) renderStage(stageLast); loadStageSettings(); }
    };
    try { use((await api("GET", "/api/stage/calibration")).um_per_step); } catch (e) { /* default shows blank */ }
    if (inp.dataset.bound) return;
    inp.dataset.bound = "1";
    inp.addEventListener("change", async () => {
      try {
        use((await api("POST", "/api/stage/calibration", { um_per_step: inp.value })).um_per_step);
        toast(`Stage: ${inp.value} µm per step`, "ok");
      } catch (e) { toast(e.message, "err"); loadStageCal(); }
    });
  }

  // Recording tab: the hardware poll rate, and what it achieves.
  async function hwPollInit() {
    const inp = $("rec-hw-hz"), out = $("rec-hw-measured");
    if (!inp) return;
    const show = p => {
      if (document.activeElement !== inp) inp.value = +p.hz.toFixed(3);
      out.textContent = p.measured_hz ? `${p.measured_hz} Hz` : "";
    };
    const read = async () => { try { show(await api("GET", "/api/hardware/poll")); } catch (e) { /* next tick */ } };
    inp.addEventListener("change", async () => {
      try { show(await api("POST", "/api/hardware/poll", { hz: Number(inp.value) })); toast(`Hardware poll: ${inp.value} Hz`, "ok"); }
      catch (e) { toast(e.message, "err"); read(); }
    });
    await read();
    setInterval(() => {
      if (document.querySelector('.mini-pane[data-pane="recording"]')?.classList.contains("active")) read();
    }, 2000);
  }

  async function gridInit() {
    if (!$("grid-box")) return;
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem(GRID_KEY) || "null"); } catch (e) { /* none */ }
    gridReady = true;
    gridRestore(saved);
    await gridRefreshScripts();
    gridSetMode(gridS.mode);
    gridSetDesign(gridS.design);
    try { gridSetImage(JSON.parse(localStorage.getItem(GRID_KEY + ".image") || "null")); } catch (e) { gridSetImage(null); }
    gridSetWhat(gridS.what);
    gridWaitSummary();

    $("btn-grid-origin").addEventListener("click", () => gridDefine(true));
    $("btn-grid-apply").addEventListener("click", () => gridDefine(false));
    $("btn-grid-reset").addEventListener("click", async () => {
      const recorded = ((gridS.data || {}).texts || []).length || gridDef() && (Object.values(gridS.data.cells || {}).some(c => (c.runs || []).length)
        || Object.keys((gridS.data.markers || {}).corners || {}).length);
      if (!await askConfirm({ title: "Reset the grid?",
        body: recorded ? "The current grid_data.json, with its runs, is kept as grid_data_<time>.json."
          : "The grid and its origin are cleared.", okLabel: "Reset" })) return;
      try {
        gridS.sel.clear(); gridS.detail = null; gridS.plan = null;
        gridApply(await api("POST", "/api/oneoffs/grid/reset"));
        setMsg($("grid-msg"), "Grid reset", "ok");
      } catch (e) { setMsg($("grid-msg"), e.message, "err"); }
    });
    $("btn-grid-max").addEventListener("click", () => { $("grid-speed").value = $("grid-accel").value = STAGE_MAX; gridPersist(); });
    $("btn-grid-3d").addEventListener("click", () => { gridSet3d(!gridS.view3d); gridPersist(); gridDraw(); });
    $("grid-i-view").addEventListener("change", e => { gridSet3d(e.target.value === "3d"); gridPersist(); gridDraw(); });
    setInterval(() => { if (gridS.what === "image" && gridS.status && gridS.status.busy) gridImageMsg(); }, 1000);   // the progress timer
    const setWs = async body => {
      try { gridApply(await api("POST", "/api/oneoffs/grid/workspace", body)); } catch (e) { toast(e.message, "err"); }
    };
    for (const b of $("grid-ws").querySelectorAll("button"))
      b.addEventListener("click", () => { $("grid-center").checked = true; gridPersist(); setWs({ corner: b.dataset.corner }); });
    $("grid-record").addEventListener("change", gridSyncButtons);
    $("grid-record").checked = true;        // some browsers keep a form's state over a reload
    $("btn-grid-ws-clear").addEventListener("click", () => setWs({ clear: true }));
    $("grid-t-tracker").addEventListener("change", e => {
      e.target.dataset.want = e.target.value; gridS.plan = null; gridPersist(); gridRenderDetail();
    });
    $("btn-grid-run").addEventListener("click", gridRun);
    $("btn-grid-move").addEventListener("click", () => gridMoveTo(gridS.detail));
    $("btn-grid-markers").addEventListener("click", () => gridMarkers(null));
    $("btn-grid-arrays").addEventListener("click", gridLayArrays);
    $("btn-grid-go-start").addEventListener("click", () => gridGoDump("start"));
    $("btn-grid-go-end").addEventListener("click", () => gridGoDump("end"));
    $("btn-grid-m-defaults").addEventListener("click", () => {
      for (const id of Object.values(GRID_MARKERS)) $(id).value = $(id).defaultValue;
      gridPersist(); gridDraw(); gridTextMsg();
    });
    $("btn-grid-text").addEventListener("click", gridText);
    $("btn-grid-image").addEventListener("click", gridImage);
    $("btn-grid-i-resume").addEventListener("click", async () => {
      try { await api("POST", "/api/oneoffs/grid/image/start", { resume: true }); }
      catch (e) { toast(e.message.replace(/^BUSY: /, ""), "err"); }
      gridPoll();
    });
    $("btn-grid-i-load").addEventListener("click", () => $("grid-i-file").click());
    $("grid-i-file").addEventListener("change", e => { const f = e.target.files[0]; e.target.value = ""; if (f) gridLoadImage(f); });
    let imageTimer = null;
    for (const id of Object.values(GRID_IMAGE))
      $(id).addEventListener("input", () => { clearTimeout(imageTimer); imageTimer = setTimeout(() => { gridPersist(); gridImagePlan(); }, 200); });
    for (const b of $("grid-what").querySelectorAll("button"))
      b.addEventListener("click", () => { gridSetWhat(b.dataset.what); gridPersist(); });
    let textTimer = null;
    for (const id of Object.values(GRID_TEXT))
      $(id).addEventListener("input", () => { clearTimeout(textTimer); textTimer = setTimeout(() => { gridPersist(); gridTextPlan(); }, 200); });
    $("grid-m-speed").addEventListener("input", gridTextMsg);
    for (const b of $("grid-mode").querySelectorAll("button"))
      b.addEventListener("click", () => { gridSetMode(b.dataset.mode); gridPersist(); });
    for (const b of $("grid-design").querySelectorAll("button"))
      b.addEventListener("click", () => { gridSetDesign(b.dataset.design); gridPersist(); });
    $("btn-grid-lhs").addEventListener("click", gridLhsGenerate);
    for (const id of ["grid-lhs-reps", "grid-lhs-seed"]) $(id).addEventListener("input", gridLhsChanged);
    $("grid-script-sel").addEventListener("change", e => {
      e.target.dataset.want = e.target.value;
      gridS.plan = null; gridRenderVars(); gridRenderDetail(); gridPersist();
    });
    $("btn-grid-select").addEventListener("click", () => gridSetSelecting(!gridS.selecting));
    $("btn-grid-none").addEventListener("click", () => { gridS.sel.clear(); gridSelCount(); gridDraw(); });
    $("btn-grid-all").addEventListener("click", () => {
      const g = gridDef();
      if (!g) return;
      for (let r = 0; r < g.rows; r++) for (let c = 0; c < g.cols; c++)
        if (!gridDone(gridKey(r, c))) gridS.sel.add(gridKey(r, c));
      gridSelCount(); gridDraw();
    });
    const settings = [...Object.values(GRID_WAITS), ...Object.values(GRID_MARKERS), ...Object.values(GRID_TRIGGER),
      ...Object.values(GRID_ARRAYS), "grid-t-keep", "grid-t-dumps", "grid-ws-fit", "grid-center", "grid-order",
      "grid-serp", "grid-speed", "grid-accel", "grid-split"];
    for (const id of settings) $(id).addEventListener("change", () => { gridWaitSummary(); gridPersist(); gridDraw(); gridDumpPlan(); });

    const cv = $("grid-canvas");
    // Zoom: the wheel, about the cursor (1× to 32×); pan: Ctrl- or middle-drag.
    cv.addEventListener("wheel", e => {
      e.preventDefault();
      const r = cv.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top;
      const Z = gridS.zoom || new DOMMatrix(), k = Math.min(32, Math.max(1, Z.a * Math.exp(-e.deltaY * 0.0015)));
      gridS.zoom = k === 1 ? null : new DOMMatrix().translate(x, y).scale(k / Z.a).translate(-x, -y).multiply(Z);
      gridDraw();
    }, { passive: false });
    cv.addEventListener("mousemove", e => {
      if (!e.buttons) gridS.drag = gridS.pan = null;    // released outside the canvas
      if (gridS.pan && gridS.zoom) {
        gridS.zoom = new DOMMatrix().translate(e.clientX - gridS.pan[0], e.clientY - gridS.pan[1]).multiply(gridS.zoom);
        gridS.pan = [e.clientX, e.clientY]; return gridDraw();
      }
      gridShowHover(gridHit(e));
    });
    cv.addEventListener("mouseleave", () => gridShowHover(null));
    cv.addEventListener("mousedown", e => {
      if (e.button === 1 || e.ctrlKey) { gridS.pan = [e.clientX, e.clientY]; e.preventDefault(); return; }
      gridS.drag = gridHit(e);
    });
    cv.addEventListener("mouseup", e => {
      if (gridS.pan) { gridS.pan = null; return; }
      const from = gridS.drag, hit = gridHit(e);
      gridS.drag = null;
      if (!hit) return;
      if (e.detail >= 2 && hit.key != null) return;   // the second click of a double-click: see dblclick
      gridDraw();                                      // the drag preview ends
      if (hit.marker) { gridS.detail = `marker_${hit.marker}`; gridDraw(); gridRenderDetail(); return; }
      if (gridS.mode === "auto" && gridS.selecting) { gridSelectHit(hit, from && from.key != null ? from : null); return; }
      if (hit.key == null) return;
      gridS.detail = hit.key; gridS.plan = null;
      gridDraw(); gridRenderDetail();
    });
    // Double-click: move the stage there. While selecting, the first click's
    // toggle is undone, so a double-click never changes the selection.
    cv.addEventListener("dblclick", async e => {
      const hit = gridHit(e);
      if (!hit || hit.key == null) return;
      const t = gridS.lastToggle;
      if (gridS.selecting && t && t.key === hit.key && performance.now() - t.at < 1000) {
        t.add ? gridS.sel.delete(t.key) : gridS.sel.add(t.key);
        gridS.lastToggle = null; gridSelCount();
      }
      gridS.detail = hit.key; gridS.plan = null;
      gridDraw(); gridRenderDetail();
      gridMoveTo(hit.key);
    });

    // The workspace is the Recording tab's Folder: follow it.
    let folderTimer = null;
    $("rec-dir").addEventListener("input", () => { clearTimeout(folderTimer); folderTimer = setTimeout(gridLoad, 600); });
    document.querySelector('.mini-tab[data-pane="oneoffs"]')?.addEventListener("click", () => {
      gridRefreshScripts(); requestAnimationFrame(gridDraw); gridPoll();
    });
    window.addEventListener("resize", gridDraw);
    $("grid-box").closest("details")?.addEventListener("toggle", () => requestAnimationFrame(gridDraw));
    setInterval(gridPoll, 500);
    await gridLoad();
    gridPoll();
  }

  window.PaneSettings.init({
    api,
    reload: (what) => {
      if (what === "filters") loadFilters();
      if (what === "trackers") loadTrackers();
      if (what === "stage") loadStageSettings();
    },
    filters: () => filterDefs,
    savedConfig: () => configCache,
    trackers: () => ({ list: trackersCache, selected: selectedTracker }),
    stage: () => stageSettingsCache,
  });

  initScriptEditor();
  loadSavedConfig();
  refreshPumpRanges();
  loadCameraInfo();
  loadOptics();
  loadStageSettings();
  // The tracker editor stays hidden until a tracker is selected, and the array's
  // Fit to walls button lives inside it. Loading the list at startup is what makes
  // that button reachable at all.
  loadTrackers();
  loadEncoderInfo();
  lhsInit();
  depoInit();
  gridInit();
  hwPollInit();
  loadStageCal();
  connect();
  connectTrackers();
  setupConsole();
  setupMiniConsole();
  setupCamBar();
})();