"""Image processing filter pipeline , Qt parity: named filters, param schemas,
enable state, live params, drag-drop order."""
from __future__ import annotations
import threading
import time
import cv2
import numpy as np

from . import timings
from .state import state


from typing import Callable

_pipeline = None

# Filters whose underlying OpenCV call rejects 16-bit input. Verified against
# this machine's OpenCV 5.0.0, not assumed: cv2.bilateralFilter,
# cv2.fastNlMeansDenoising and cv2.adaptiveThreshold all raise on a uint16
# array, while GaussianBlur, cv2.threshold (manual AND Otsu), cv2.inRange,
# cv2.bitwise_not and CLAHE all work natively at both depths.
#
# This is why they are greyed out at 12-bit rather than silently failing: apply()
# catches per-filter exceptions and moves on, so an unguarded one would show as
# "enabled" in the UI while doing nothing to the image.
NEEDS_8BIT = ("bilateral", "fastnlmeans", "adaptthresh")

# Full-scale value for a bit depth. Thresholds, filter params and plots are all
# expressed in NATIVE units , 0..255 at 8-bit, 0..4095 at 12-bit , so what the
# operator dials in is what the hardware is actually compared against, with no
# hidden 0..255 abstraction to reinterpret on a depth change.
FULL_SCALE = {8: 255, 12: 4095}


def full_scale(bit_depth: int) -> int:
    return FULL_SCALE.get(12 if int(bit_depth) == 12 else 8, 255)


def _needs_8bit(name: str) -> bool:
    return name in NEEDS_8BIT


def as_gray(frame):
    """Return `frame` as a 2-D single-channel image, converting only if needed.

    The camera delivers 2-D grey natively (Mono8 / Mono16 via pylon), so on the
    live path this is a no-op , a `ndim` test, not a conversion. It exists for
    the one case that is genuinely 3-channel: a yuv420p video file, which
    OpenCV hands back as BGR even though R==G==B on every pixel (verified on
    test.mkv). That file is converted exactly ONCE here, at the entry to the
    filter chain, and never converted back.

    That is the whole point of the change. The old closures each did
    cvtColor(BGR2GRAY) on the way in and cvtColor(GRAY2BGR) on the way out, per
    filter, on the full frame , seven full-frame conversions per frame to
    represent one grey value. Keeping the frame 2-D also cuts every downstream
    copy, resize and JPEG from 7 MB to 2.35 MB at 8-bit.
    """
    if getattr(frame, "ndim", 2) == 2:
        return frame
    return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)


def full_scale_for(frame) -> int:
    """The maximum value representable in `frame`'s dtype: 255 or 4095.

    Derived from the ARRAY, not from the pipeline's configured depth, so a frame
    that arrived at a different depth than the pipeline believes (a video file
    on a 12-bit-configured session) is still scaled by its own range.
    """
    return 4095 if getattr(frame, "dtype", np.uint8) == np.uint16 else 255


def get_pipeline() -> "FilterPipeline":
    """Module-level singleton shared by camera/sim producers and endpoints."""
    global _pipeline
    if _pipeline is None:
        _pipeline = FilterPipeline()
    return _pipeline


# Option B: processed.mkv is sampled at 30 fps (operator visual reference).
# Sampling at 30 fps reduces recording-processed queue puts, allocations and
# compose work by 95%, eliminating GIL contention so capture and raw.mkv run
# at full 565+ fps unconstrained.
_rec_filt_start = 0.0
_rec_filt_count = 0
_rec_filt_target_fps = 30.0


def reset_rec_filt_clock(target_fps: float = 30.0):
    global _rec_filt_start, _rec_filt_count, _rec_filt_target_fps
    _rec_filt_start = 0.0
    _rec_filt_count = 0
    _rec_filt_target_fps = float(target_fps) if target_fps and target_fps > 0 else 30.0


def ingest_frame(frame, source_frame_n=None) -> None:
    """FILTER THREAD turn: stash the raw frames, run the pipeline, publish,
    enqueue for the tracker.

    P7C: this used to be called by the capture thread, which meant filtering ran
    inside the grab loop and a slow filter stalled the camera. The capture
    thread now only grabs and hands the frame to `Q_raw`; this function is
    driven from the filter thread off that pool.

    `source_frame_n` was stamped at the grab and is passed straight through --
    it is the join key between data.csv rows and encoded video frames, so it
    must reach the saver unchanged rather than being counted here.
    """
    from .state import (broadcast_frame, set_raw16_frame, set_raw_frame, Q_filt,
                        rec_feed_put)
    t_ing = time.perf_counter()
    if frame.dtype == np.uint16:
        # Native 12-bit. The frame is passed through at its own depth , there is
        # deliberately NO software reduce here any more.
        #
        # There used to be: `(frame >> 8).astype(np.uint8)`, on every frame,
        # because the capture path hardcoded Mono12p and then undid it. That cost
        # 7.5 ms/frame on this camera, measured live, and threw away 4 more bits
        # than the sensor captured on the way. The camera is now opened at the
        # depth the operator asked for (camera.py::_apply_pixel_format), so
        # 8-bit arrives as uint8 and 12-bit arrives as uint16 , neither needs
        # converting, and the filter chain below is verified to work natively at
        # both depths.
        #
        # The 16-bit original is still stashed, unchanged, for 16-bit recording.
        set_raw16_frame(frame)
    else:
        set_raw16_frame(None)
    # The trackers measure the physical scene, not the view the operator has
    # dialled in. Channel walls are geometry, so they must not move when someone
    # enables log transform or a histogram mask. The notebook thresholds the raw
    # grayscale for the same reason.
    set_raw_frame(frame)
    t_pipe = time.perf_counter()
    result = get_pipeline().apply(frame)
    timings.record("Filters", "ingest_total", (time.perf_counter() - t_pipe) * 1000.0)
    # The single publish for this frame. It lives here rather than in the camera
    # loop because ingest_frame is the one place that knows what is being
    # published (the FILTERED frame); the camera loop used to publish a second,
    # unfiltered copy of the same frame immediately afterwards.
    t_pub = time.perf_counter()
    broadcast_frame(result, source_frame_n)
    timings.record("Publish", "broadcast", (time.perf_counter() - t_pub) * 1000.0)
    # P7C: hand the filtered frame to the tracker pool. This is the second of
    # the two thread hops, so the index stamped at the grab crosses another
    # boundary here and must travel with the payload rather than be recomputed.
    Q_filt.put(result, source_frame_n)
    # Option B: processed.mkv is visual only, sampled at 30 fps.
    # The filter and tracker threads keep running at full capture speed; only
    # the processed recording feed is rate-sampled, cutting 95% of queue and
    # compose overhead.
    if state.recording:
        t_now = time.perf_counter()
        global _rec_filt_start, _rec_filt_count, _rec_filt_target_fps
        if _rec_filt_start == 0.0:
            _rec_filt_start = t_now
            _rec_filt_count = 0
        elapsed = t_now - _rec_filt_start
        half_interval = 0.5 / _rec_filt_target_fps
        expected_frames = int((elapsed + half_interval) * _rec_filt_target_fps) + 1
        if _rec_filt_count < expected_frames:
            _rec_filt_count += 1
            rec_feed_put("filtered", result, source_frame_n)
    # P7C: published by the producer of this pool, not by a timer. A background
    # sweep would report a figure the pipeline had not reached yet; here the
    # count is current by construction.
    state.pool_drops_filtered = Q_filt.drops
    # The whole entry point, inclusive. Without this the sum of the individual
    # rows sat ~8 ms below frame_total and there was no way to see which
    # unmeasured region owned the gap; the panel's own consistency check is what
    # surfaced it.
    timings.record("Filters", "ingest_frame", (time.perf_counter() - t_ing) * 1000.0)
    # P7E: the FILTER thread's own total. `frame_total` no longer contains any
    # of this work, so without a total here there is nothing for the filter rows
    # to reconcile against and the panel's self-check has no meaning for them.
    timings.record("Total", "filter_total", (time.perf_counter() - t_ing) * 1000.0)


# ── Filter thread (P7C) ───────────────────────────────────────────────
# Drains Q_raw and runs one ingest_frame turn per frame. Started at app
# startup, stopped at shutdown, and deliberately NOT restarted per source: a
# source switch empties the pool, and a thread that outlives the source is what
# keeps a single consumer for the whole process lifetime.
#
# The poll interval is a floor on latency only when the app is IDLE. When
# frames are arriving, `take()` succeeds immediately and the wait never
# happens, so this costs nothing at rate; it exists so the thread does not
# spin a core when the camera is stopped.
_FILTER_IDLE_WAIT = 0.002
_filter_stop = threading.Event()
_filter_thread = None
_filter_stop_lock = threading.Lock()


def _filter_loop():
    from .state import Q_raw as _pool
    while not _filter_stop.is_set():
        item = _pool.take()
        if item is None:
            _filter_stop.wait(_FILTER_IDLE_WAIT)
            continue
        frame, source_frame_n = item
        try:
            ingest_frame(frame, source_frame_n)
        except Exception:
            # One bad frame must not end the thread: that failure mode is
            # invisible from the browser (the view just freezes) and persists
            # until the process restarts. ingest_frame already swallows
            # per-filter exceptions, so this only catches faults in the
            # surrounding bookkeeping.
            import traceback
            traceback.print_exc()


def start_filter_thread():
    """Start the filter thread. Idempotent."""
    global _filter_thread
    with _filter_stop_lock:
        if _filter_thread is not None and _filter_thread.is_alive():
            return
        _filter_stop.clear()
        _filter_thread = threading.Thread(
            target=_filter_loop, name="filter", daemon=True)
        _filter_thread.start()


def stop_filter_thread():
    global _filter_thread
    with _filter_stop_lock:
        _filter_stop.set()
        thread, _filter_thread = _filter_thread, None
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=1.0)


class FilterPipeline:
    """Chain of named, parameterized image filters with schema + enable state."""

    def __init__(self):
        self._prev_frame_buffer: list = []
        self._pre_mask_frame = None
        # Last value cv2.THRESH_OTSU picked, so the UI can offer it as a
        # recommendation. None until the filter has run in Otsu mode.
        # Published in NATIVE units (0..4095 at 12-bit): cv2 computed it at that
        # scale, so reporting anything else would be a conversion the operator
        # then has to undo by hand.
        self.otsu_value: int | None = None
        self.filters: list[dict] = []
        # The bit depth the schema is currently expressed in. Set by
        # set_bit_depth(); 8 until a camera says otherwise.
        self.bit_depth = 8
        self._register_builtins()

    def set_bit_depth(self, bit_depth: int, rescale: bool = True) -> bool:
        """Move the pipeline to a bit depth, rescaling threshold-like params.

        Params flagged `scale` are levels on the greyscale (threshold value,
        histogram mask min/max). When the depth changes they are multiplied by
        the ratio of the two full-scale values, so a threshold of 128 at 8-bit
        becomes 2048 at 12-bit and means the SAME physical brightness. This
        happens automatically on a depth change: switching 8 -> 12 is a change
        of units, and silently reinterpreting 128 as 128/4095 would leave every
        gate effectively open with nothing on screen saying so.

        Returns True if anything was rescaled.
        """
        depth = 12 if int(bit_depth) == 12 else 8
        if depth == self.bit_depth:
            return False
        full_new = full_scale(depth)
        base = full_scale(8)
        changed = False
        for f in self.filters:
            for p in f["params_schema"]:
                if not p.get("scale") or p["type"] != "int":
                    continue
                v = f["params"].get(p["key"])
                if not isinstance(v, (int, float)):
                    continue
                # Clamp into the CURRENT range before converting. Without this a
                # round trip 8 -> 12 -> 8 drifts: 128 -> 2056 -> round(2056/255)
                # = 257, clamped to 255, so the operator's threshold silently
                # moved every time they toggled the depth. Clamping first pins
                # 255 to 255, and 128 -> 2056 -> 128 exactly.
                current_full = full_scale(self.bit_depth)
                v = min(current_full, max(0, v))
                f["params"][p["key"]] = int(min(full_new, max(0, round(v / current_full * full_new))))
                changed = True
        self.bit_depth = depth
        self.rebuild()
        return changed

    # ── registry ─────────────────────────────────────────────
    def _register_builtins(self):
        defs = [
            ("clahe", "CLAHE", [
                {"key": "clip_limit", "type": "float", "min": 0.5, "max": 20, "step": 0.5, "default": 2.0},
                {"key": "tile_grid", "type": "int", "min": 2, "max": 32, "step": 1, "default": 8},
            ]),
            ("gaussian", "Gaussian Blur", [
                {"key": "kernel", "type": "int", "min": 1, "max": 31, "step": 2, "default": 5},
                {"key": "sigma", "type": "float", "min": 0, "max": 10, "step": 0.1, "default": 1.0},
            ]),
            ("bilateral", "Bilateral", [
                {"key": "diameter", "type": "int", "min": 1, "max": 31, "step": 1, "default": 9},
                {"key": "sigma_color", "type": "int", "min": 1, "max": 200, "step": 1, "default": 75},
                {"key": "sigma_space", "type": "int", "min": 1, "max": 200, "step": 1, "default": 75},
            ]),
            ("fastnlmeans", "Fast Nl Means", [
                {"key": "h", "type": "int", "min": 1, "max": 30, "step": 1, "default": 10},
                {"key": "template", "type": "int", "min": 7, "max": 21, "step": 2, "default": 7},
                {"key": "search", "type": "int", "min": 11, "max": 41, "step": 2, "default": 21},
            ]),
            ("adaptthresh", "Adaptive Thresh", [
                {"key": "block", "type": "int", "min": 3, "max": 99, "step": 2, "default": 11},
                {"key": "c", "type": "int", "min": -50, "max": 50, "step": 1, "default": 2},
                {"key": "method", "type": "choice", "options": ["Mean", "Gaussian"], "default": "Mean"},
            ]),
            ("histogram_mask", "Histogram Mask", [
                {"key": "hist_min", "type": "int", "min": 0, "max": 254, "step": 1,
                 "default": 0, "label": "Min", "scale": True,
                 "title": "Pixels darker than this are masked out"},
                {"key": "hist_max", "type": "int", "min": 1, "max": 255, "step": 1,
                 "default": 255, "label": "Max", "scale": True,
                 "title": "Pixels brighter than this are masked out"},
            ]),
            ("threshold", "Threshold", [
                # `scale: True` marks a param whose min/max/default are stated at
                # 8-bit and are re-expressed for the active depth, so the UI
                # offers 0..4095 at 12-bit instead of clamping a 2048 to 255.
                # Verified: cv2.threshold works natively on uint16 with both
                # THRESH_BINARY and THRESH_OTSU, so this is a range change, not a
                # capability one.
                {"key": "value", "type": "int", "min": 0, "max": 255, "step": 1,
                 "default": 128, "label": "Value", "scale": True,
                 "title": "Greyscale level the image is split at"},
                # Manual uses `value` verbatim; Otsu ignores it and lets
                # cv2.THRESH_OTSU pick the split for each frame.
                {"key": "mode", "type": "choice", "options": ["Manual", "Otsu"], "default": "Manual",
                 "label": "Mode", "title": "Otsu picks the split from each frame automatically"},
            ]),
            ("log_transform", "Log Transform", [
                {"key": "gain", "type": "float", "min": 0.1, "max": 4.0, "step": 0.05,
                 "default": 1.0, "label": "Gain",
                 "title": "Brightens the image before thresholding. 1.0 leaves it alone."},
            ]),
            # No parameters: a straight per-channel inversion, so there is
            # nothing to tune. Cheap (one OpenCV pass, no colour conversion),
            # unlike histogram_mask's cvtColor + inRange + bitwise_and.
            ("invert", "Invert", []),
            # `label`/`title` on the params are not decoration: the card renderer
            # shows them verbatim, and these are the names a droplet-printing
            # operator actually recognises. The bare keys ("delta", "threshold")
            # say nothing, and H3 exists to keep the readable ones from being
            # stripped back to the keys again.
            ("frame_diff", "Frame Diff", [
                {"key": "delta", "type": "int", "min": 1, "max": 30, "step": 1,
                 "default": 1, "label": "Lag",
                 "title": "Frame gap: compare against the frame this many frames ago"},
                {"key": "threshold", "type": "int", "min": 0, "max": 255, "step": 1,
                 "default": 30, "label": "Noise",
                 "title": "Noise floor: ignore differences below this grey level"},
            ]),
        ]
        for name, label, params in defs:
            self.filters.append({
                "name": name, "label": label, "params_schema": params,
                "enabled": False, "params": {p["key"]: p["default"] for p in params},
                # P20: "global" or "roi". Global is the default so drawing an ROI
                # can never silently change what a filter does to the frame.
                "scope": "global",
            })
        self.rebuild()

    def get(self, name: str) -> dict | None:
        return next((f for f in self.filters if f["name"] == name), None)

    def set(self, name: str, enabled: bool, params: dict = None, scope: str = None):
        """Enable/disable + update params/scope; rebuilds closure.

        `scope` is validated rather than trusted: an unrecognised value would
        otherwise silently behave as global (apply() only special-cases "roi"),
        so a typo from the client would look like it worked.
        """
        f = self.get(name)
        if f is None:
            raise KeyError(f"unknown filter {name}")
        if params:
            for k, v in params.items():
                if k in f["params"]:
                    f["params"][k] = v
        if scope is not None:
            if scope not in ("global", "roi"):
                raise ValueError(f"scope must be 'global' or 'roi', got {scope!r}")
            f["scope"] = scope
        f["enabled"] = bool(enabled)
        self.rebuild(name)

    def set_order(self, names: list[str]):
        """Reorder filter list by name (drag-drop)."""
        order = [n for n in names if self.get(n)]
        by_name = {f["name"]: f for f in self.filters}
        rest = [f for f in self.filters if f["name"] not in order]
        self.filters = [by_name[n] for n in order] + rest
        self.rebuild()

    @property
    def order(self) -> list[str]:
        return [f["name"] for f in self.filters]

    def as_list(self) -> list[dict]:
        # P20: `scope` is part of the public shape now, so the UI can offer the
        # switch. f.get, not f[...], so a filters.json written before P20 (which
        # has no scope key) still loads instead of raising KeyError.
        #
        # `params_schema` is re-expressed for the ACTIVE bit depth: a param
        # flagged `scale` has its max/default multiplied by the full-scale
        # ratio, so the spin boxes offer 0..4095 at 12-bit instead of clamping
        # everything the operator types to 255. The stored value passes through
        # unchanged, because set_bit_depth() already moved it.
        #
        # `available` / `unavailable_reason` let the UI grey out the three
        # filters whose OpenCV call rejects 16-bit, rather than letting them
        # fail silently inside apply()'s per-filter except.
        full = full_scale(self.bit_depth)
        base = full_scale(8)
        out = []
        for f in self.filters:
            schema = []
            for p in f["params_schema"]:
                q = dict(p)
                if q.get("scale") and q["type"] == "int" and full != base:
                    factor = full / base
                    q["max"] = int(round(q["max"] * factor))
                    q["default"] = int(round(q["default"] * factor))
                schema.append(q)
            eight_only = f["name"] in NEEDS_8BIT
            out.append({**{k: f.get(k) for k in
                           ("name", "label", "params_schema", "enabled", "params", "scope")},
                        "params_schema": schema,
                        "available": not (eight_only and self.bit_depth == 12),
                        "unavailable_reason": (
                            f"{f['label']} is unavailable at 12-bit capture: OpenCV's "
                            f"underlying call rejects 16-bit input. Switch to 8-bit to use it."
                            if (eight_only and self.bit_depth == 12) else None)})
        return out

    def rebuild(self, only: str | None = None):
        """(Re)build closures for all filters (or one)."""
        for f in self.filters:
            if only and f["name"] != only:
                continue
            f["_fn"] = self._build(f["name"], f["params"])

    # ── filter factories ─────────────────────────────────────
    def _build(self, name: str, p: dict) -> Callable:
        fn = self._build_raw(name, p)
        return self._guard(name, fn)

    def _guard(self, name: str, fn: Callable) -> Callable:
        """Wrap a filter so a misuse fails LOUDLY and predictably.

        Three of the registered filters reject 16-bit input at the OpenCV level
        (bilateralFilter, fastNlMeansDenoising, adaptiveThreshold , verified, not
        assumed). Their closure therefore only sees frames the pipeline has
        already validated, and this wrapper turns any residual mismatch into a
        message naming the filter and the reason, rather than letting the bare
        cv2 exception reach the per-frame handler in apply() , which prints and
        moves on, so the operator sees a filter that is switched on, appears in
        the list, and silently does nothing.
        """
        def _fn(frame):
            if _needs_8bit(name) and frame.dtype != np.uint8:
                raise ValueError(
                    f"filter {name!r} requires 8-bit input, got "
                    f"{'16' if frame.dtype == np.uint16 else frame.dtype.name}. "
                    f"It is unavailable at 12-bit capture.")
            return fn(frame)
        return _fn

    def _build_raw(self, name: str, p: dict) -> Callable:
        # Every closure below works on a 2-D grey image and returns 2-D grey.
        #
        # They used to each open with cvtColor(BGR2GRAY) and close with
        # cvtColor(GRAY2BGR) , a round trip to the same value, twice per filter,
        # on the full frame. With the camera now delivering native grey the BGR
        # form no longer even exists on the path; where a 3-channel frame DOES
        # arrive (a yuv420p video file, which OpenCV hands back as BGR even
        # though every channel is equal , verified), `as_gray()` converts once
        # at the entry and the result stays 2-D for the rest of the pipeline.
        if name == "clahe":
            def _fn(frame):
                clahe = cv2.createCLAHE(clipLimit=p["clip_limit"],
                                        tileGridSize=(int(p["tile_grid"]), int(p["tile_grid"])))
                return clahe.apply(as_gray(frame))
            return _fn
        if name == "gaussian":
            k = int(p["kernel"]) | 1  # ensure odd
            def _fn(frame):
                return cv2.GaussianBlur(frame, (k, k), p["sigma"])
            return _fn
        if name == "bilateral":
            def _fn(frame):
                return cv2.bilateralFilter(frame, int(p["diameter"]),
                                           p["sigma_color"], p["sigma_space"])
            return _fn
        if name == "fastnlmeans":
            # ponytail: slow at full res; acceptable ceiling, upgrade = GPU/ROI
            def _fn(frame):
                return cv2.fastNlMeansDenoising(as_gray(frame), None, p["h"],
                                                int(p["template"]), int(p["search"]))
            return _fn
        if name == "adaptthresh":
            def _fn(frame):
                method = (cv2.ADAPTIVE_THRESH_MEAN_C if p["method"] == "Mean"
                          else cv2.ADAPTIVE_THRESH_GAUSSIAN_C)
                b = int(p["block"]) | 1
                return cv2.adaptiveThreshold(as_gray(frame), 255, method,
                                             cv2.THRESH_BINARY, b, p["c"])
            return _fn
        if name == "threshold":
            # The classic global threshold, on the grey image. Otsu is the same
            # call with the flag set: cv2 returns the value it chose, so the
            # split is reported rather than hidden.
            otsu = p["mode"] == "Otsu"
            def _fn(frame):
                flag = cv2.THRESH_BINARY | (cv2.THRESH_OTSU if otsu else 0)
                # cv2 returns (threshold_used, image). With THRESH_OTSU the
                # returned threshold is the value IT chose, ignoring `value` ,
                # that is the recommendation, so record it for the UI. Reported
                # in NATIVE units (e.g. 2056 at 12-bit) because cv2 chose it on
                # the frame's own scale.
                chosen, out = cv2.threshold(as_gray(frame), float(p["value"]), 255, flag)
                if otsu:
                    self.otsu_value = int(round(chosen))
                return out
            return _fn
        if name == "histogram_mask":
            def _fn(frame):
                gray = as_gray(frame)
                mask = cv2.inRange(gray, p["hist_min"], p["hist_max"])
                return cv2.bitwise_and(gray, gray, mask=mask)
            return _fn
        if name == "log_transform":
            def _fn(frame):
                gray = as_gray(frame).astype(np.float32)
                # Normalise to the frame's own full scale rather than a literal
                # 255, so the curve is identical at 8-bit and 12-bit and does
                # not crush a 12-bit image to its bottom sixth. `gain` scales
                # the curve about full scale; at 1.0 this is exactly the previous
                # behaviour, so the default cannot change an existing setup.
                top = float(full_scale_for(gray))
                c = top / np.log(1 + max(np.max(gray), 1))
                out = np.clip(c * np.log(1 + gray) * float(p.get("gain", 1.0)), 0, top)
                return out.astype(gray.dtype if gray.dtype == np.uint16 else np.uint8)
            return _fn
        if name == "invert":
            # bitwise_not inverts each channel independently, so a colour frame
            # inverts correctly and a grey one inverts correctly too. The 255-x
            # arithmetic would be wrong here: it collapses the channels and turns
            # any colour into a grey.
            def _fn(frame):
                return cv2.bitwise_not(frame)
            return _fn
        if name == "frame_diff":
            def _fn(frame):
                gray = as_gray(frame).astype(np.float32)
                buf = self._prev_frame_buffer
                if buf and buf[-1].shape != gray.shape:
                    buf.clear()  # ROI size changed
                if len(buf) < p["delta"]:
                    buf.append(gray)
                    return frame
                prev = buf[-p["delta"]]
                diff = cv2.absdiff(gray, prev).astype(np.uint8)
                diff[diff < p["threshold"]] = 0
                # Normalised to 0..255 regardless of input depth: this is a
                # per-frame DIFFERENCE display, not a measurement, and a
                # 12-bit difference stretched over 0..4095 would be invisible.
                return cv2.normalize(diff, None, 0, 255, cv2.NORM_MINMAX)
            return _fn
        return lambda frame: frame

    # ── application ──────────────────────────────────────────
    # P20: per-filter scope, replacing the hardcoded ROI_SCOPED set. It used to
    # be a fixed list of three, so a filter's behaviour changed under the
    # operator the moment an ROI was drawn: these three became ROI-only while
    # everything else stayed global, with nothing on screen saying so. `scope`
    # is now a per-filter property, defaults to "global", and is meaningless
    # without an ROI (the UI greys it out and apply() falls back to global).

    @staticmethod
    def _roi_bounds(result: np.ndarray, roi) -> tuple | None:
        """Clamp the ROI to the frame, or None if there is no usable area.

        Factored out because the grouping loop compares consecutive filters'
        bounds: two ROI filters may only share a group if they write back to the
        SAME box, or the single writeback would land in the wrong place. A
        2-pixel minimum is kept from the original code , below that the region
        is a degenerate drag and the filter silently did nothing.
        """
        if not roi:
            return None
        h, w = result.shape[:2]
        x1, y1 = max(0, int(roi[0])), max(0, int(roi[1]))
        x2, y2 = min(w, int(roi[2])), min(h, int(roi[3]))
        if x2 - x1 > 2 and y2 - y1 > 2:
            return (x1, y1, x2, y2)
        return None

    def apply(self, frame: np.ndarray) -> np.ndarray:
        result = frame
        roi = getattr(self, "roi", None)
        # P20: with no ROI there is nothing for "roi" scope to mean, so it is
        # treated as global. Enforced here as well as in the UI because a stale
        # client (or a cleared ROI) could otherwise leave a filter flagged "roi"
        # that silently behaves globally , and then flip to ROI-only the instant
        # a region is drawn, with nothing on screen having changed.
        if not roi:
            for f in self.filters:
                if f.get("scope") == "roi":
                    f["scope"] = "global"
        # The histogram is the instrument you use to *choose* the mask range, so
        # it must not be measured on the mask's own output: that zeroes every
        # out-of-range pixel into bin 0 and reshapes the very distribution being
        # inspected. Stash a reference (no copy) to the frame as it stands just
        # before histogram_mask runs; `histogram_frame` falls back to the
        # displayed frame when the mask is off, which is already correct.
        # log_transform is included here: it rescales the histogram itself, so
        # including it would let the log toggle move the peaks being hunted.
        self._pre_mask_frame = None
        t_apply = time.perf_counter()
        # The ONE place a 3-channel frame is converted. A yuv420p video file
        # arrives as BGR from OpenCV even though every channel is equal, and
        # converting here , once, before the chain, instead of inside every
        # closure , means the rest of apply() can assume 2-D throughout: the
        # ROI slice, the composite writeback, and every consumer of the result.
        # On the live camera this is an `ndim` test and returns the same object.
        result = as_gray(result)
        # ROI-scoped filters are GROUPED, not applied one at a time.
        #
        # Consecutive ROI filters run as a sub-chain on ONE slice of the frame,
        # and the full-frame copy happens ONCE at the end of the group. The
        # previous code copied the entire frame once PER ROI filter, so two
        # filters meant two 2.35 MB memcpys per frame (measured 1.36 ms) to
        # write back a region that is 593x192 , about 5% of the pixels.
        #
        # A global filter between two ROI filters ends the group, because the
        # global one has to see and produce a whole frame.
        i = 0
        n = len(self.filters)
        while i < n:
            f = self.filters[i]
            i += 1
            if not f["enabled"]:
                continue
            try:
                if f["name"] in ("histogram_mask", "log_transform") and self._pre_mask_frame is None:
                    self._pre_mask_frame = result
                bounds = self._roi_bounds(result, roi) if roi else None
                if bounds and f.get("scope") == "roi":
                    x1, y1, x2, y2 = bounds
                    # Collect the whole run of consecutive ROI filters, so the
                    # copy and the writeback are paid once for the group.
                    group = [f]
                    while i < n:
                        nxt = self.filters[i]
                        if (not nxt["enabled"] or nxt.get("scope") != "roi"
                                or self._roi_bounds(result, roi) != bounds):
                            break
                        group.append(nxt)
                        i += 1
                    sub = result[y1:y2, x1:x2]
                    for gf in group:
                        label = f"{gf['name']} (roi)"
                        t_f = time.perf_counter()
                        sub = gf["_fn"](sub)
                        timings.record("Filters", label, (time.perf_counter() - t_f) * 1000.0)
                    t_c = time.perf_counter()
                    result = result.copy()
                    result[y1:y2, x1:x2] = sub[: y2 - y1, : x2 - x1]
                    timings.record("Filters", "roi_copy", (time.perf_counter() - t_c) * 1000.0)
                    continue
                t_f = time.perf_counter()
                result = f["_fn"](result)
                timings.record("Filters", f["name"], (time.perf_counter() - t_f) * 1000.0)
            except Exception as e:
                print(f"[filter] {f['name']} error: {e}")
        timings.record("Filters", "filter_total", (time.perf_counter() - t_apply) * 1000.0)
        # Publishes the existing (previously dead) state field so /api/state
        # carries the headline filter cost alongside everything else.
        state.filter_timings_ms = timings.snapshot().get("Filters", {}).get(
            "filter_total", {}).get("ms", 0.0)
        return result

    def histogram_frame(self) -> np.ndarray | None:
        """The frame the histogram should be measured on.

        Excludes the filters that exist to *shape* the view (histogram_mask,
        log_transform) so that adjusting them cannot move the distribution you
        are reading. Returns None when nothing was excluded, meaning the
        displayed frame is already the right thing to measure.
        """
        return self._pre_mask_frame

    def histogram(self, frame: np.ndarray, roi: tuple[int, int, int, int] | None) -> list[int]:
        """256-bin grayscale histogram of frame or ROI."""
        region = frame
        if roi:
            x1, y1, x2, y2 = [int(v) for v in roi]
            h, w = frame.shape[:2]
            x1, y1 = max(0, min(x1, w - 1)), max(0, min(y1, h - 1))
            x2, y2 = max(x1 + 1, min(x2, w)), max(y1 + 1, min(y2, h))
            region = frame[y1:y2, x1:x2]
        region = as_gray(region)
        # Always 256 bins, at both depths, scaled to the frame's own range. A
        # 12-bit frame has 16x the levels of an 8-bit one; handing calcHist a
        # [0,4096) range would return 4096 bins and break the 256-bin plot, and
        # handing it [0,256) on a 0..4095 array would pile 15/16 of every
        # image into the last bin. So the RANGE follows the depth and the BIN
        # COUNT does not , the operator still reads a 0..255-shaped histogram,
        # which is what the mask Min/Max boxes and their drag handles assume.
        top = full_scale_for(region)
        hist = cv2.calcHist([region], [0], None, [256], [0, top + 1]).flatten()
        return [int(v) for v in hist]