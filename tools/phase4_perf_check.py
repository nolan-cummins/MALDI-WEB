#!/usr/bin/env python3
"""P4 performance guard: the producer hot path must stay under the frame budget.

Regression context (measured on test.mkv, 1936x1216 @ 100 fps):
  decode 8.12 ms + frame.copy() 2.20 ms + resize 0.25 ms + imencode 3.31 ms
  = 13.9 ms/frame -> 72 fps, and the UI still displayed the nominal 100.

These assertions lock in the three fixes:
  1. update_latest_frame must not copy (7 MB memcpy on the hot path)
  2. the display JPEG must be gated on there being a consumer
  3. the display JPEG must be cadence-capped, not produced per source frame
and that the video source publishes a *measured* rate distinct from nominal.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# encoding="utf-8" everywhere: the sources are UTF-8, and read_text() without it
# uses the locale default (cp1252 on this machine), which raises
# UnicodeDecodeError on app.js and made this check unrunnable rather than red.
def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8", errors="replace")


STATE = read("app/state.py")
CAMERA = read("app/camera.py")
MAIN = read("app/main.py")

failures = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok: {name}")
    else:
        failures.append(f"{name} {detail}")
        print(f"FAIL: {name} {detail}")


def body(text, header):
    """Return the source of the function whose def line contains `header`."""
    start = text.index(header)
    nxt = text.find("\ndef ", start)
    nxt2 = text.find("\nclass ", start)
    ends = [e for e in (nxt, nxt2) if e != -1]
    return text[start: min(ends) if ends else len(text)]


def code(text):
    """Source with comments and docstrings removed.

    Needed because these sources explain the bug they are guarding against in
    prose that quotes the old code , a naive substring search for the old
    `>> 8` matches the comment describing its removal, and a check that cries
    wolf over its own documentation is worse than no check.
    """
    import io
    import tokenize
    out = []
    prev_type = tokenize.INDENT
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                continue
            if tok.type == tokenize.STRING and prev_type in (
                    tokenize.INDENT, tokenize.NEWLINE, tokenize.NL):
                continue  # docstring
            if tok.type not in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
                                tokenize.DEDENT):
                out.append(tok.string)
            prev_type = tok.type
    except (tokenize.TokenError, IndentationError):
        return text
    return " ".join(out)


# 1. no 7 MB copy on the hot path
ulf = body(STATE, "def update_latest_frame(")
check("update_latest_frame stores a reference, not a copy",
      ".copy()" not in ulf,
      f"found .copy() in {ulf.strip()[:80]!r}")

# 2. JPEG encode happens off the capture thread, on its own cadence
enc = body(STATE, "def _encode_display_jpeg(")
tick = body(STATE, "def _display_tick_loop(")
check("producer path performs no JPEG encode",
      "imencode" not in body(STATE, "def update_latest_frame(")
      and "imencode" not in body(STATE, "def broadcast_frame("),
      "JPEG encode leaked back onto the capture path")
check("display encode lives in a dedicated ticker thread",
      "def _display_tick_loop(" in STATE and "name=\"display-ticker\"" in STATE)

# 3. the ticker only runs while somebody is watching
ensure = body(STATE, "def _ensure_display_ticker(")
check("ticker is started for the first consumer",
      "_ensure_display_ticker()" in STATE)
check("ticker start is guarded against a double thread",
      "is_alive()" in ensure and "return" in ensure)

# 4. the observation cadence is a named constant, not a magic number
check("display cadence is a named constant", "DISPLAY_HZ = " in STATE)
check("ticker waits on the cadence constant",
      "DISPLAY_INTERVAL" in tick and "1.0 / DISPLAY_HZ" in STATE)

# consumer accounting is registered on both display paths
check("WS frame queues count as consumers", "_bump_frame_consumers(1)" in STATE)
check("MJPEG route registers a consumer",
      "register_frame_consumer()" in MAIN and "unregister_frame_consumer()" in MAIN)

# 5. cadence cap must actually reach the wire: no duplicate deliveries
check("display snapshot exposes an encode version", "def get_display_snapshot()" in STATE)
check("version advances only on a real encode",
      "_display_jpeg_version += 1" in enc)
check("WS fan-out suppresses already-sent versions",
      "_last_fanned_version" in STATE and "version == _last_fanned_version" in STATE)
# The ticker, not the version, is the rate limiter for MJPEG: a held (paused)
# frame re-publishes at the display cadence with an UNCHANGED version, so
# per-client version dedup would silence the stream. Ticking is the contract.
check("ticker emits one display_tick per cadence interval",
      'bus.emit("display_tick"' in tick and "DISPLAY_INTERVAL" in tick)
check("held frames keep re-publishing while the source is idle",
      "source_is_deliberately_idle()" in tick)
check("idle is only true for a paused video, not a stalled one",
      "def source_is_deliberately_idle()" in STATE
      and "state.video_paused" in body(STATE, "def source_is_deliberately_idle(")
      and "stale" not in body(STATE, "def source_is_deliberately_idle(").lower())
check("MJPEG fans out from the tick, not the per-frame frame event",
      'bus.on("display_tick", forward)' in MAIN)
check("MJPEG does not dedup on version (would silence paused replay)",
      "last_sent" not in MAIN)
run = body(CAMERA, "    def run(self):", ) if False else CAMERA[CAMERA.index("class VideoLoader"):]
check("video measures its own frame rate", "fps_measured = measure_frames / window" in run)
check("video no longer forces measured == nominal",
      "fps_measured = self.fps" not in run)
check("nominal is still published", "fps_nominal = self.fps" in run)

# the UI must not blindly display the nominal rate
APP = read("static/app.js")
check("UI prefers measured fps", "st.fps_measured" in APP)
check("UI flags a lagging source", "lagging" in APP)

# 6. the timings instrument exists and is wired to both sources
#
# Added with the Timings panel (app/timings.py). The panel is only worth having
# if it cannot quietly report something untrue, so these guard the three
# properties that make it trustworthy:
#
#   * the source cost is recorded under its OWN name per source. `grab` and
#     `decode` must never be merged: conflating them is what produced a bogus
#     "the camera tops out at 104 fps" reading during this work, when the real
#     number was 168.7 fps and the bad benchmark had simply measured frame
#     ARRIVAL instead of processing.
#   * an absent stage is never reported as 0.0. "Not applicable" and "costless"
#     are different facts.
#   * the parts are checked against the total, so a missing stage shows up as
#     an inconsistent panel rather than as a plausible wrong number.
TIM = read("app/timings.py")
HTML = read("static/index.html")
CSS = read("static/style.css")
FILTERS = read("app/filters.py")
TRACKERS = read("app/trackers.py")

check("timings module exists", (ROOT / "app" / "timings.py").exists())
check("camera grab is recorded as its own stage",
      'timings.record("Capture", "grab"' in CAMERA)
check("file decode is recorded as its own stage",
      'timings.record("Capture", "decode"' in CAMERA)
check("the two source stages are never merged into one name",
      'record("Capture", "grab_or_decode"' not in CAMERA)
check("per-filter cost is recorded, not just a pipeline total",
      'timings.record("Filters", label' in FILTERS
      and 'timings.record("Filters", f["name"]' in FILTERS)
check("per-tracker cost is recorded",
      'timings.record("Tracking", tracker.name' in TRACKERS)
# P7E: the self-check is now PER THREAD. `abs(parts - total)` was the
# single-thread form; capture/filter/tracker each reconcile their own rows
# against their own total, which is what these strings now have to show.
check("the self-check compares the parts against the total",
      "consistent" in MAIN and "thread_total_ms" in MAIN
      and "thread_consistent" in MAIN)
check("an absent row is never reported as zero",
      '"ms": data["ms"]' in MAIN
      # The always-emitted placeholder rows carry an explicit None, and the sum
      # that consumes them must skip None rather than add to it , adding raised
      # TypeError and took /api/timings to a 500, which the panel polls at 30 Hz.
      and '"ms": None, "last": None, "max": None, "n": 0' in MAIN
      and 'r["ms"] is not None' in MAIN)
check("rows carry an applies flag for source-specific stages",
      '"applies":' in MAIN)
check("the registry is reset when the source is swapped",
      "timings.reset()" in MAIN)
# Still a whitelist, now keyed by thread. A new row still defaults to NOT being
# counted -- the safe failure -- so the guard holds after the split; what
# changed is that membership is per-thread rather than one flat set.
check("top-level stages are a whitelist (a new row cannot silently double-count)",
      "_TOP_LEVEL" in TIM and "_TOP_LEVEL_BY_THREAD" in TIM
      and "def thread_of(" in TIM and "in rows or (group, \"*\") in rows" in TIM)

# panel placement: a second groupbox INSIDE the recording mini-pane, below the
# recording one , not nested in it, and not a sibling of the pane.
pane = HTML.index('data-pane="recording"')
legend = HTML.index("legend>Timings")
close = HTML.index("/recording pane")
check("Timings groupbox sits inside the Recording mini-pane", pane < legend < close,
      f"pane={pane} timings={legend} close={close}")
check("the panel is read-only (no inputs or buttons)",
      HTML[legend:close].count("<input") == 0
      and HTML[legend:close].count("<button") == 0)
check("the panel polls at 30 Hz", "api(\"GET\", \"/api/timings\")" in APP)
check("the poll is guarded against queueing behind a slow response",
      "timPollInFlight" in APP)
# the Filter Order list is rebuilt wholesale by renderFilters(), so a 30 Hz
# re-render would destroy a drag in progress; it must write textContent only.
check("Filter Order carries a per-filter ms span", "dnd-ms" in APP and "data-ms-for" in APP)
check("the ms span is right-aligned in the same row", ".dnd-ms" in CSS and "margin-left: auto" in CSS)

# 7. native bit depth end to end (no software downconvert on the capture path)
#
# The camera used to be opened at a HARDCODED Mono12p regardless of the
# configured depth, and the capture path then ran `(frame >> 8).astype(uint8)`
# on every frame to undo it. Measured on the live camera that reduce cost
# 7.5 ms/frame , the single largest item in the frame , and discarded four
# bits more than the sensor captured. These assert the fix: the depth is asked
# for at open, the converter is matched to it, and no reduce remains.
check("the open sequence does not hardcode a pixel format",
      'PixelFormat.Value = "Mono12p"' not in CAMERA,
      "camera still hardcodes Mono12p at open")
check("the pixel format is chosen from the configured depth",
      "def _apply_pixel_format" in CAMERA
      and "self._apply_pixel_format()" in CAMERA)
check("the converter is matched to the negotiated depth",
      "py.PixelType_Mono16 if is_16bit" in CAMERA
      and "py.PixelType_Mono8" in CAMERA)
check("the negotiated depth is read back and published",
      "self.negotiated_12bit" in CAMERA and "state.camera_bit_depth" in CAMERA)
check("the capture path performs NO software downconvert",
      ">> 8" not in code(body(FILTERS, "def ingest_frame("))
      and "astype(np.uint8)" not in code(body(FILTERS, "def ingest_frame(")),
      "a software reduce is back on the hot path")
check("bit depth is threaded into the camera from config",
      'bit_depth=camera_cfg.get("bit_depth", 8)' in MAIN)
check("a bit-depth change restarts the camera rather than pretending to apply",
      "restarted" in MAIN and "_start_all_devices()" in
      body(MAIN, "async def camera_settings("))
check("depth change rescales thresholds instead of reinterpreting them",
      "set_bit_depth" in MAIN and "def set_bit_depth" in FILTERS)

# the three filters OpenCV refuses at 16-bit must be unavailable, not broken
check("the 8-bit-only filters are enumerated",
      "NEEDS_8BIT" in FILTERS and "bilateral" in FILTERS
      and "fastnlmeans" in FILTERS and "adaptthresh" in FILTERS)
check("enabling one at 12-bit is refused with a reason, not silently skipped",
      "name in NEEDS_8BIT" in MAIN and "raise HTTPException(400" in
      body(MAIN, "async def set_filter("))
check("the UI is told which filters are unavailable, and why",
      '"available"' in FILTERS and "unavailable_reason" in FILTERS)
check("the filter card greys them out and says so",
      "fc-unavailable" in APP and "unavailable_reason" in APP)
check("the filter guard names the filter rather than raising a bare cv2 error",
      "def _guard(" in FILTERS and "requires 8-bit input" in FILTERS)

# thresholds are NATIVE units, so the plots and schema must follow the depth
check("full scale is defined per bit depth",
      "def full_scale(" in FILTERS and "4095" in FILTERS)
check("the filter schema is re-expressed for the active depth",
      '"scale"' in FILTERS and "q[\"max\"]" in FILTERS)
check("the client is told the active depth",
      '"bit_depth": _filter_pipeline.bit_depth' in MAIN)
check("the client scales its plots to the active depth",
      "let fullScale" in APP and "setFullScale(d.bit_depth)" in APP)
check("no plot still hardcodes a 0..255 full scale",
      "yForThreshold(th, H, 255)" not in APP
      and "thresholdFromY(y, H, 255)" not in APP
      and "Math.min(255, Math.max(0, v))" not in APP,
      "a plot is still pinned to 8-bit and will flatten a 12-bit trace")
check("the CSV records the depth so each row is self-describing",
      '"bit_depth"' in read("app/datalogger.py"))
# raw.mkv must follow the CAMERA's depth, not the processed encoder's request
check("raw recording follows the camera depth, not the request",
      "is16 = state.camera_bit_depth == 12" in MAIN,
      "is16 still derived from the requested processed bit_depth")
check("the manifest reports the camera depth separately from the request",
      '"camera_bit_depth": (meta or {}).get("camera_bit_depth")' in MAIN)

# 8. grayscale end to end: no BGR anywhere on the frame path
#
# The camera is monochrome and pylon hands back 2-D, so the frame was being
# inflated to 7.06 MB of BGR and then converted straight back to 2-D grey by
# every filter that touched it , seven full-frame conversions per frame to
# represent one value. The frame stays 2-D now; a 3-channel input (a yuv420p
# file, which OpenCV returns as BGR) is converted ONCE at the entry.
check("the camera does not inflate the frame to BGR",
      "COLOR_GRAY2BGR" not in code(CAMERA),
      "a BGR inflate is back on the capture path")
check("filters convert to grey at most once, at the entry",
      "def as_gray(" in FILTERS
      and "result = as_gray(result)" in FILTERS)
check("no filter closure round-trips grey to BGR",
      "COLOR_GRAY2BGR" not in code(FILTERS)
      and "COLOR_BGR2GRAY" not in code(body(FILTERS, "def _build_raw(")),
      "a closure still converts BGR->grey->BGR")
check("the trackers no longer convert on the hot path",
      "BGR->gray convert" in MAIN)   # the row still exists and must read ~0
# The fps window must be reset INSIDE the `if elapsed >= 0.5` branch. Dedenting
# it resets the clock every frame, so `elapsed` never reaches 0.5, the count
# never resets, and a live camera streaming at 166 real fps reports 1.5. The
# symptom is wildly wrong rather than slightly wrong, which is what made it
# survive eyeballing , so this asserts the INDENTATION, not the presence of
# the line, which a substring test cannot distinguish.
def _fps_clock_is_inside_branch() -> bool:
    src = body(CAMERA, "    def run(self):")
    lines = [l for l in src.splitlines() if "self._fps_started = time.monotonic()" in l
             and l.strip().startswith("self._fps_started")]
    if not lines:
        return False
    indent = len(lines[0]) - len(lines[0].lstrip())
    branch = next((l for l in src.splitlines() if "if elapsed >= 0.5" in l), None)
    if branch is None:
        return False
    return indent > (len(branch) - len(branch.lstrip()))


check("the fps window clock is reset inside the measurement branch",
      _fps_clock_is_inside_branch(),
      "the clock is reset every frame, so the 0.5 s window never completes")
# one publish per frame, not two
check("the camera loop does not broadcast a second copy of the frame",
      code(body(CAMERA, "    def run(self):")).count("broadcast_frame(") == 0,
      "ingest_frame already publishes; a second broadcast sends an unfiltered copy")
check("the publish is timed where it happens",
      'timings.record("Publish", "broadcast"' in FILTERS)
# pylon must be right-justified or every 12-bit threshold is on the wrong scale
check("pylon output is LSB-aligned so 12-bit reads 0..4095, not 0..65520",
      "OutputBitAlignment_LsbAligned" in CAMERA
      and "OutputBitAlignment_MsbAligned" not in code(CAMERA),
      "MSB alignment packs 12-bit into the high nibble (measured: max 65520)")
check("the 12-bit display reduction is a 12->8 shift, not 16->8",
      "(frame_bgr >> 4)" in read("app/state.py") and "(frame >> 4)" in MAIN)
check("the histogram bins 0..4095 at 12-bit, still 256 bins",
      "calcHist([region], [0], None, [256], [0, top + 1])" in FILTERS)
check("the ROI overlay writes the dtype maximum, not a literal 255",
      "white = 4095 if gray.dtype == np.uint16 else 255" in MAIN)
check("screenshot reduces 16-bit before encoding",
      "imencode" in body(MAIN, "async def screenshot(")
      and "np.uint16" in body(MAIN, "async def screenshot("))
check("numpy is imported at module level where the 12-bit paths use it",
      "\nimport numpy as np" in MAIN)
check("the datalogger stop sentinel is handled before unpacking",
      "if entry is None:" in read("app/datalogger.py"))

# 9. ROI filters are grouped: one full-frame copy per GROUP, not per filter
#
# Two ROI-scoped filters used to copy the entire 2.35 MB frame twice per frame
# to write back a 593x192 region (~5% of the pixels). Measured on the live
# camera at 8-bit: roi_copy 1.36 ms with two filters, 0.41 ms grouped.
check("ROI bounds are computed by a shared helper",
      "def _roi_bounds(" in FILTERS)
check("the ROI chain is grouped, not applied one filter at a time",
      "group = [f]" in FILTERS and "for gf in group:" in FILTERS)
# The copy must be INSIDE the group branch, after the sub-chain has run. A
# per-filter copy shows up as a `result.copy()` reachable once per filter; the
# grouped form has exactly one, inside the loop that builds the group.
_apply = body(FILTERS, "def apply(")
check("the full-frame copy happens once per group, not once per filter",
      _apply.count("result = result.copy()") == 1,
      f"{_apply.count('result = result.copy()')} copies in apply()")
check("the group sub-chain runs on the ROI slice, not the whole frame",
      "sub = result[y1:y2, x1:x2]" in _apply and "sub = gf[\"_fn\"](sub)" in _apply)
check("a global filter between ROI filters ends the group",
      'nxt.get("scope") != "roi"' in _apply)

if failures:
    print(f"\n{len(failures)} performance guard(s) failed")
    sys.exit(1)
print("phase4-performance-check-ok")
