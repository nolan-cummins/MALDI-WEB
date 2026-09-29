"""Image processing filter pipeline — Qt parity: named filters, param schemas,
enable state, live params, drag-drop order."""
from __future__ import annotations
import cv2
import numpy as np


from typing import Callable

_pipeline = None

def get_pipeline() -> "FilterPipeline":
    """Module-level singleton shared by camera/sim producers and endpoints."""
    global _pipeline
    if _pipeline is None:
        _pipeline = FilterPipeline()
    return _pipeline


def ingest_frame(frame) -> None:
    """Single producer entry point: stash raw 12-bit, downconvert to 8-bit,
    run the filter pipeline, broadcast. Called from camera/sim threads."""
    from .state import broadcast_frame, set_raw16_frame, set_raw_frame
    if frame.dtype == np.uint16:
        set_raw16_frame(frame)
        frame = (frame >> 8).astype(np.uint8)  # Qt parity: MSB-aligned >>8
    else:
        set_raw16_frame(None)
    # The trackers measure the physical scene, not the view the operator has
    # dialled in. Channel walls are geometry, so they must not move when someone
    # enables log transform or a histogram mask. The notebook thresholds the raw
    # grayscale for the same reason.
    set_raw_frame(frame)
    broadcast_frame(get_pipeline().apply(frame))


class FilterPipeline:
    """Chain of named, parameterized image filters with schema + enable state."""

    def __init__(self):
        self._prev_frame_buffer: list = []
        self._pre_mask_frame = None
        # Last value cv2.THRESH_OTSU picked, so the UI can offer it as a
        # recommendation. None until the filter has run in Otsu mode.
        self.otsu_value: int | None = None
        self.filters: list[dict] = []
        self._register_builtins()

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
                 "default": 0, "label": "Min",
                 "title": "Pixels darker than this are masked out"},
                {"key": "hist_max", "type": "int", "min": 1, "max": 255, "step": 1,
                 "default": 255, "label": "Max",
                 "title": "Pixels brighter than this are masked out"},
            ]),
            ("threshold", "Threshold", [
                {"key": "value", "type": "int", "min": 0, "max": 255, "step": 1, "default": 128,
                 "label": "Value", "title": "Greyscale level the image is split at"},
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
        return [{**{k: f.get(k) for k in
                    ("name", "label", "params_schema", "enabled", "params", "scope")}}
                for f in self.filters]

    def rebuild(self, only: str | None = None):
        """(Re)build closures for all filters (or one)."""
        for f in self.filters:
            if only and f["name"] != only:
                continue
            f["_fn"] = self._build(f["name"], f["params"])

    # ── filter factories ─────────────────────────────────────
    def _build(self, name: str, p: dict) -> Callable:
        if name == "clahe":
            def _fn(frame):
                clahe = cv2.createCLAHE(clipLimit=p["clip_limit"],
                                        tileGridSize=(int(p["tile_grid"]), int(p["tile_grid"])))
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                return cv2.cvtColor(clahe.apply(gray), cv2.COLOR_GRAY2BGR)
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
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                d = cv2.fastNlMeansDenoising(gray, None, p["h"], int(p["template"]), int(p["search"]))
                return cv2.cvtColor(d, cv2.COLOR_GRAY2BGR)
            return _fn
        if name == "adaptthresh":
            def _fn(frame):
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                method = (cv2.ADAPTIVE_THRESH_MEAN_C if p["method"] == "Mean"
                          else cv2.ADAPTIVE_THRESH_GAUSSIAN_C)
                b = int(p["block"]) | 1
                d = cv2.adaptiveThreshold(gray, 255, method, cv2.THRESH_BINARY, b, p["c"])
                return cv2.cvtColor(d, cv2.COLOR_GRAY2BGR)
            return _fn
        if name == "threshold":
            # The classic global threshold, on the grey image. Otsu is the same
            # call with the flag set: cv2 returns the value it chose, so the
            # split is reported rather than hidden.
            otsu = p["mode"] == "Otsu"
            def _fn(frame):
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                flag = cv2.THRESH_BINARY | (cv2.THRESH_OTSU if otsu else 0)
                # cv2 returns (threshold_used, image). With THRESH_OTSU the
                # returned threshold is the value IT chose, ignoring `value` —
                # that is the recommendation, so record it for the UI.
                chosen, out = cv2.threshold(gray, float(p["value"]), 255, flag)
                if otsu:
                    self.otsu_value = int(round(chosen))
                return cv2.cvtColor(out, cv2.COLOR_GRAY2BGR)
            return _fn
        if name == "histogram_mask":
            def _fn(frame):
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                mask = cv2.inRange(gray, p["hist_min"], p["hist_max"])
                return cv2.bitwise_and(frame, frame, mask=mask)
            return _fn
        if name == "log_transform":
            def _fn(frame):
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
                # c normalises so the brightest pixel lands at 255; `gain` scales
                # the curve about that. At 1.0 this is exactly the previous
                # behaviour, so the default cannot change an existing setup.
                c = 255.0 / np.log(1 + max(np.max(gray), 1))
                out = np.clip(c * np.log(1 + gray) * float(p.get("gain", 1.0)), 0, 255)
                return cv2.cvtColor(out.astype(np.uint8), cv2.COLOR_GRAY2BGR)
            return _fn
        if name == "invert":
            # bitwise_not inverts each channel independently, so a colour frame
            # inverts correctly. The 255-x arithmetic would be wrong here: it
            # collapses the channels and turns any colour into a grey.
            def _fn(frame):
                return cv2.bitwise_not(frame)
            return _fn
        if name == "frame_diff":
            def _fn(frame):
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
                buf = self._prev_frame_buffer
                if buf and buf[-1].shape != gray.shape:
                    buf.clear()  # ROI size changed
                if len(buf) < p["delta"]:
                    buf.append(gray)
                    return frame
                prev = buf[-p["delta"]]
                diff = cv2.absdiff(gray, prev).astype(np.uint8)
                diff[diff < p["threshold"]] = 0
                diff_norm = cv2.normalize(diff, None, 0, 255, cv2.NORM_MINMAX)
                return cv2.cvtColor(diff_norm, cv2.COLOR_GRAY2BGR)
            return _fn
        return lambda frame: frame

    # ── application ──────────────────────────────────────────
    # P20: per-filter scope, replacing the hardcoded ROI_SCOPED set. It used to
    # be a fixed list of three, so a filter's behaviour changed under the
    # operator the moment an ROI was drawn: these three became ROI-only while
    # everything else stayed global, with nothing on screen saying so. `scope`
    # is now a per-filter property, defaults to "global", and is meaningless
    # without an ROI (the UI greys it out and apply() falls back to global).

    def apply(self, frame: np.ndarray) -> np.ndarray:
        result = frame
        roi = getattr(self, "roi", None)
        # P20: with no ROI there is nothing for "roi" scope to mean, so it is
        # treated as global. Enforced here as well as in the UI because a stale
        # client (or a cleared ROI) could otherwise leave a filter flagged "roi"
        # that silently behaves globally — and then flip to ROI-only the instant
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
        for f in self.filters:
            if not f["enabled"]:
                continue
            try:
                if f["name"] in ("histogram_mask", "log_transform") and self._pre_mask_frame is None:
                    self._pre_mask_frame = result
                if roi and f.get("scope") == "roi":
                    # apply inside the histogram ROI only, composite back
                    h, w = result.shape[:2]
                    x1, y1 = max(0, roi[0]), max(0, roi[1])
                    x2, y2 = min(w, roi[2]), min(h, roi[3])
                    if x2 - x1 > 2 and y2 - y1 > 2:
                        sub = f["_fn"](result[y1:y2, x1:x2])
                        result = result.copy()
                        result[y1:y2, x1:x2] = sub[: y2 - y1, : x2 - x1]
                        continue
                result = f["_fn"](result)
            except Exception as e:
                print(f"[filter] {f['name']} error: {e}")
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
        if region.ndim == 3:
            region = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
        hist = cv2.calcHist([region], [0], None, [256], [0, 256]).flatten()
        return [int(v) for v in hist]