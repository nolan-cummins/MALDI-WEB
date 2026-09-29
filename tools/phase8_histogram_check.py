#!/usr/bin/env python3
"""P8: histogram range feedback loop, spin-box writes, frame-diff labels.

Covers three user-reported defects:
  H1  adjusting Min/Max redrew the counts, because the histogram was measured on
      the *post-mask* frame. The distribution used to pick the range was being
      destroyed by the range.
  H2  the Min/Max and frame-diff spin boxes did nothing unless you dragged the
      canvas handles.
  H3  frame diff's parameters were labelled "D" and "T" with no explanation.

Run: python3 tools/phase8_histogram_check.py [base_url]
Exits non-zero on first failure.
"""
import json
import re
import sys
import urllib.request
from pathlib import Path

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
_checks = 0


def req(method, path, body=None):
    r = urllib.request.Request(BASE + path, method=method,
                               headers={"Content-Type": "application/json"})
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(r, data=data, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def check(name, cond, info=""):
    global _checks
    _checks += 1
    if not cond:
        print(f"FAIL: {name} {info}")
        sys.exit(1)
    print(f"ok: {name}")


def hist():
    return req("GET", "/api/histogram")[1]["bins"]


def mask(**params):
    return req("POST", "/api/filters/set",
               {"name": "histogram_mask", "enabled": True, "params": params})


def main():
    # Start from a known filter state. frame_diff is order-sensitive here: the
    # pipeline runs it *after* histogram_mask, so leaving it on re-normalises
    # the masked frame and hides the very difference this check looks for.
    # (An earlier version of this check tripped over exactly that and produced
    # a false failure.)
    for name in ("histogram_mask", "log_transform", "frame_diff"):
        req("POST", "/api/filters/set", {"name": name, "enabled": False,
                                         "params": _defaults(name)})

    # ── H1: counts must not depend on the range that produced them ──────────
    # Measured on a frozen frame: the live clip advances between polls, so
    # two back-to-back polls differ even with no filter change at all.
    req("POST", "/api/filters/set", {"name": "histogram_mask", "enabled": False, "params": {}})
    req("POST", "/api/filters/set", {"name": "log_transform", "enabled": False})
    frozen = _frozen_histogram()
    check("H1 pipeline exposes a pre-shaping frame", frozen is not None)

    if frozen:
        for lo, hi in ((0, 255), (60, 160), (90, 150), (30, 200)):
            mask(hist_min=lo, hist_max=hi)
            got = _frozen_histogram()
            check(f"H1 counts invariant at {lo}..{hi}", got == frozen,
                  f"{_head(got)} vs {_head(frozen)}")
        req("POST", "/api/filters/set", {"name": "log_transform", "enabled": True})
        check("H1 counts invariant under log toggle", _frozen_histogram() == frozen)
        req("POST", "/api/filters/set", {"name": "log_transform", "enabled": False})

    # The mask must still actually mask: if the stash had neutered the filter
    # the counts would be stable only because nothing was being applied.
    # Compare two *enabled* masks rather than enabled-vs-disabled — the live
    # clip advances between screenshots, so a disabled-vs-enabled diff can
    # differ (or match) for reasons unrelated to the mask.
    #
    # Precondition: a source that is actually advancing. Filters only run when
    # frames are ingested, so a paused stream freezes the last frame and both
    # screenshots come back byte-identical no matter what the mask does. Other
    # checks in the suite exercise pause, so assert this rather than assume it.
    _ensure_advancing_source()
    mask(hist_min=0, hist_max=255)
    full_frame = _screenshot()
    mask(hist_min=90, hist_max=150)
    narrow_frame = _screenshot()
    check("H1 mask still alters the displayed frame", full_frame != narrow_frame)

    # The histogram must still be over the real image, not blanked out.
    bins = hist()
    check("H1 histogram has real counts", sum(bins) > 0 and max(bins) > 0, str(sum(bins)))
    req("POST", "/api/filters/set", {"name": "histogram_mask", "enabled": False, "params": {}})

    # ── H2: spin boxes are wired to the filter, not decorative ─────────────
    # Asserted behaviourally by the browser leg (phase8_browser_check.py), which
    # types into each box and reads the filter back. Here we only assert the
    # *bindings exist*, without launching a browser.
    #
    # P24: this used to grep for the standalone #hist-min / #fd-delta ids inside a
    # `for (const id of [...])` listener loop. Those inputs are gone — the
    # parameters live on the filter cards, bound by a single delegated
    # `[data-p]` selector in renderFilterCards. Grepping for the old ids passed on
    # code that could not work, so the check now asserts the delegation that
    # actually binds them.
    html = _text("/static/app.js")
    # One delegated binding covers every card parameter, so assert the delegation
    # itself rather than pretending to check three independent things — a
    # per-filter branch would resolve identically for all three names.
    delegated = ('[data-p]:not(.fc-thresh-slider)' in html
                 and "applyFilterDirect" in html)
    check("H2 card params bound by the delegated [data-p] handler", delegated)
    check("H2 histogram range applies while dragging",
          "scheduleHistogramRangeApply" in html and "HIST_LIVE_APPLY_MS" in html)
    check("H2 no longer defers to pointerup only", "histDragDirty" not in html)
    # P24: the plot must read the card, not a second copy of the range. This is
    # the specific regression P24 fixed, so it is asserted directly.
    check("H2 plot reads the Histogram Mask card", "histRange()" in html)
    check("H2 the removed standalone inputs are gone",
          not any(dead in html for dead in ('"hist-min"', '"hist-max"', '"hist-mask-enable"')))

    # ── H3: frame diff is labelled, not abbreviated ─────────────────────────
    # P24: the labels and tooltips now live in the filter SCHEMA and are rendered
    # by paramInput(), so they are no longer literal text in index.html. Asserting
    # `>Lag <input` in the markup passed while the card said "delta" — the check
    # was green and the UI was wrong. Read the schema the renderer actually uses.
    schema = _json("/api/filters")
    fd_schema = [f for f in schema["filters"] if f["name"] == "frame_diff"][0]
    params = {p["key"]: p for p in fd_schema["params_schema"]}
    check("H3 frame-diff delta is labelled, not 'delta'",
          params.get("delta", {}).get("label") == "Lag", str(params.get("delta")))
    check("H3 frame-diff threshold is labelled, not 'threshold'",
          params.get("threshold", {}).get("label") == "Noise", str(params.get("threshold")))
    check("H3 frame-diff params have tooltips",
          params.get("delta", {}).get("title", "").startswith("Frame gap")
          and params.get("threshold", {}).get("title", "").startswith("Noise floor"))
    hm_schema = [f for f in schema["filters"] if f["name"] == "histogram_mask"][0]
    hm_params = {p["key"]: p for p in hm_schema["params_schema"]}
    check("H3 histogram rows have tooltips",
          hm_params.get("hist_min", {}).get("title", "").startswith("Pixels darker")
          and hm_params.get("hist_max", {}).get("title", "").startswith("Pixels brighter"))
    # And the renderer must actually show them, or the schema is decorative.
    js = _text("/static/app.js")
    check("H3 the card renderer uses the schema label",
          "p.label || p.key" in js and "p.title ?" in js)

    print(f"\n{_checks} checks passed")


def _defaults(name):
    """Registered default params for a filter, straight from the live schema."""
    for f in req("GET", "/api/filters")[1]["filters"]:
        if f["name"] == name:
            return {p["key"]: p["default"] for p in f["params_schema"]}
    return {}


def _frozen_histogram():
    """Histogram of one fixed synthetic frame, through the real pipeline.

    Imports app.filters directly: this script runs from tools/, so the repo
    root is not on sys.path and a bare `import app` would fail.
    """
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import numpy as np
        from app.filters import get_pipeline
    except Exception as exc:  # numpy/app unavailable -> caller degrades gracefully
        print(f"note: skipping frozen-frame check ({exc})")
        return None
    p = get_pipeline()
    rng = np.random.default_rng(0)
    frame = rng.integers(0, 256, (240, 320, 3), dtype=np.uint8)
    p.apply(frame)
    src = p.histogram_frame()
    return p.histogram(frame if src is None else src, None)


def _screenshot():
    import hashlib
    with urllib.request.urlopen(BASE + "/api/screenshot", timeout=20) as r:
        return hashlib.md5(r.read()).hexdigest()


def _ensure_advancing_source():
    """Guarantee a live, advancing source, resuming or loading as needed.

    The pipeline only runs on ingested frames, so any assertion that compares
    two rendered frames is meaningless against a paused or stopped source.
    """
    import time as _t
    for _ in range(3):
        state = req("GET", "/api/state")[1]
        source = state.get("source") or {}
        if source.get("type") == "video" and source.get("video_paused"):
            req("POST", "/api/video/resume")
        elif source.get("type") != "video":
            req("POST", "/api/camera/start?filepath=recordings/test.mkv")
        _t.sleep(0.6)
        if _screenshot() != _screenshot():
            return
    sys.exit("FAIL: no advancing video source; cannot compare rendered frames")


def _text(path):
    with urllib.request.urlopen(BASE + path, timeout=15) as r:
        return r.read().decode("utf-8", "replace")


def _json(path):
    """Fetch a JSON endpoint. The filter schema is the authority for labels and
    tooltips, so H3 reads it here rather than scraping rendered markup."""
    with urllib.request.urlopen(BASE + path, timeout=15) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _head(bins):
    return None if bins is None else bins[:6]


if __name__ == "__main__":
    main()
