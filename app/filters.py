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
    from .state import broadcast_frame, set_raw16_frame
    if frame.dtype == np.uint16:
        set_raw16_frame(frame)
        frame = (frame >> 8).astype(np.uint8)  # Qt parity: MSB-aligned >>8
    else:
        set_raw16_frame(None)
    broadcast_frame(get_pipeline().apply(frame))


class FilterPipeline:
    """Chain of named, parameterized image filters with schema + enable state."""

    def __init__(self):
        self._prev_frame_buffer: list = []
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
                {"key": "hist_min", "type": "int", "min": 0, "max": 254, "step": 1, "default": 0},
                {"key": "hist_max", "type": "int", "min": 1, "max": 255, "step": 1, "default": 255},
                {"key": "use_roi", "type": "bool", "default": False},
            ]),
            ("log_transform", "Log Transform", []),
            ("frame_diff", "Frame Diff", [
                {"key": "delta", "type": "int", "min": 1, "max": 30, "step": 1, "default": 1},
                {"key": "threshold", "type": "int", "min": 0, "max": 255, "step": 1, "default": 30},
            ]),
        ]
        for name, label, params in defs:
            self.filters.append({
                "name": name, "label": label, "params_schema": params,
                "enabled": False, "params": {p["key"]: p["default"] for p in params},
            })
        self.rebuild()

    def get(self, name: str) -> dict | None:
        return next((f for f in self.filters if f["name"] == name), None)

    def set(self, name: str, enabled: bool, params: dict = None):
        """Enable/disable + update params; rebuilds closure."""
        f = self.get(name)
        if f is None:
            raise KeyError(f"unknown filter {name}")
        if params:
            for k, v in params.items():
                if k in f["params"]:
                    f["params"][k] = v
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
        return [{k: f[k] for k in ("name", "label", "params_schema", "enabled", "params")}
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
        if name == "histogram_mask":
            def _fn(frame):
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                mask = cv2.inRange(gray, p["hist_min"], p["hist_max"])
                return cv2.bitwise_and(frame, frame, mask=mask)
            return _fn
        if name == "log_transform":
            def _fn(frame):
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
                c = 255.0 / np.log(1 + max(np.max(gray), 1))
                return cv2.cvtColor(np.clip(c * np.log(1 + gray), 0, 255).astype(np.uint8),
                                    cv2.COLOR_GRAY2BGR)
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
    ROI_SCOPED = {"histogram_mask", "log_transform", "frame_diff"}

    def apply(self, frame: np.ndarray) -> np.ndarray:
        result = frame
        roi = getattr(self, "roi", None)
        for f in self.filters:
            if not f["enabled"]:
                continue
            try:
                if roi and f["name"] in self.ROI_SCOPED:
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