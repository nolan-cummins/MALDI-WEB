#!/usr/bin/env python3
"""P4 — filters/histogram contract.

Executable contract for the filter/histogram hardening work. Each check names
a concrete defect so a regression fails loudly instead of silently degrading
responsiveness or diverging two sources of truth.

Usage: python3 tools/phase4_filters_check.py [base_url]
"""
from __future__ import annotations
import json, sys, urllib.error, urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
APP_JS = (REPO / "static" / "app.js").read_text()
MAIN_PY = (REPO / "app" / "main.py").read_text()
STATE_PY = (REPO / "app" / "state.py").read_text()
FILTERS_PY = (REPO / "app" / "filters.py").read_text()
_fail = 0


def check(name, cond, info=""):
    global _fail
    print(("ok:   " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        _fail += 1


def body(src: str, marker: str) -> str:
    """Return the balanced-brace body following `marker` (source sanity helper)."""
    i = src.find(marker)
    if i < 0:
        return ""
    j = src.find("{", i)
    if j < 0:
        return ""
    depth, k = 0, j
    while k < len(src):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[j:k + 1]
        k += 1
    return src[j:]


def func_text(src: str, def_marker: str) -> str:
    """Return a top-level function/route body from its def to the next top-level
    decorator or def. Unlike `body`, this does not assume a brace opens the
    signature, so it works for Python (indented bodies, dict literals only as
    part of a `return`)."""
    i = src.find(def_marker)
    if i < 0:
        return ""
    rest = src[i + len(def_marker):]
    import re as _re
    m = _re.search(r"\n(?=@|\S)", rest)
    return def_marker + (rest[:m.start()] if m else rest)


def req(method, path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    r = urllib.request.Request(BASE + path, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, data=data, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def main():
    # ── BUG 1: dragging the range line applies live, but rate-limited ──
    # CONTRACT (revised in P8, superseding the original "commit only on
    # pointerup"). The original guard existed to stop one POST per pointermove
    # event; the user reported the opposite symptom — the filter only took
    # effect after the button came up, making the range hard to pick. The fix
    # keeps the flood protection as a time-based throttle and drops the
    # release-only deferral. Behaviour is asserted in phase8_browser_check.py;
    # these are the structural guards that keep the throttle from regressing.
    drag_move = body(APP_JS, 'els.histCanvas.addEventListener("pointermove"')
    drag_up = body(APP_JS, 'els.histCanvas.addEventListener("pointerup"')
    check("drag: pointermove schedules a throttled apply",
          "scheduleHistogramRangeApply()" in drag_move, drag_move[:140])
    check("drag: pointermove does not POST inline",
          "api(" not in drag_move, drag_move[:140])
    check("drag: throttle interval is bounded", "HIST_LIVE_APPLY_MS" in APP_JS)
    check("drag: release flushes the final value",
          "flushHistogramRange" in drag_up, drag_up[:140])
    check("drag: flush helper exists", "function flushHistogramRange" in APP_JS)
    check("drag: no release-only deferral flag", "histDragDirty" not in APP_JS)

    # ── BUG 2: one source of truth for histogram_mask/log/frame_diff params ──
    check("sync: histogram pane mirrors server filter state",
          "function syncHistogramControls" in APP_JS)
    check("sync: renderFilters refreshes the histogram pane",
          "syncHistogramControls()" in body(APP_JS, "function renderFilters"))

    # ── BUG 3: bounded histogram polling, no per-poll full-frame copy ──
    poll = body(APP_JS, "setInterval(async () => {")
    check("poll: has in-flight guard", "histPollInFlight" in poll or "inFlight" in poll, poll[:160])
    check("poll: guard is honoured (early return)",
          "if (" in poll and "return" in poll)
    hist_fn = func_text(MAIN_PY, "async def get_histogram")
    check("backend: histogram uses a non-copying frame read",
          "peek_latest_frame" in hist_fn and "get_latest_frame" not in hist_fn, hist_fn[:200])
    check("state: peek_latest_frame exists", "def peek_latest_frame" in STATE_PY)

    # ── BUG 4: editing a numeric filter param must not rebuild the DOM ──
    apply_filter = body(APP_JS, "async function applyFilter")
    check("filter: param change does not full-reload the list",
          "loadFilters()" not in apply_filter, apply_filter[:200])
    check("filter: in-place reconcile helper exists",
          "function reconcileFilterCard" in APP_JS)

    # ── BUG 5: dead schema param must not be advertised ──
    check("schema: dead use_roi param removed", '"use_roi"' not in FILTERS_PY)

    # ── behaviour: the API round-trips the values the UI depends on ──
    s, f = req("GET", "/api/filters")
    check("GET /api/filters 200", s == 200, str(f)[:120])
    names = {x["name"] for x in f.get("filters", [])}
    check("filter set present", {"histogram_mask", "log_transform", "frame_diff"} <= names, str(names))

    s, r = req("POST", "/api/filters/set",
               {"name": "histogram_mask", "enabled": True, "params": {"hist_min": 20, "hist_max": 200}})
    check("filter set round-trip", s == 200 and r["filter"]["params"]["hist_min"] == 20, str(r)[:160])
    s, f2 = req("GET", "/api/filters")
    mask = next(x for x in f2["filters"] if x["name"] == "histogram_mask")
    check("filter set persisted", mask["params"]["hist_max"] == 200, str(mask["params"]))

    s, h = req("GET", "/api/histogram")
    check("GET /api/histogram 256 bins", s == 200 and len(h.get("bins", [])) == 256, str(s))

    s, r = req("POST", "/api/histogram/roi", {"roi": [10, 10, 200, 200]})
    check("roi accepted", s == 200 and r.get("roi") == [10, 10, 200, 200], str(r))
    s, r = req("POST", "/api/histogram/roi", {"roi": [10, 10, 12, 12]})
    check("degenerate roi rejected", s == 400, str(r)[:120])
    req("POST", "/api/histogram/roi", {"roi": None})

    order = list(reversed(f2["order"]))
    s, _ = req("POST", "/api/filters/order", order)
    s, f3 = req("GET", "/api/filters")
    check("filter order round-trip", s == 200 and f3["order"] == order, f"{f3.get('order')} != {order}")
    req("POST", "/api/filters/order", f2["order"])
    req("POST", "/api/filters/set",
        {"name": "histogram_mask", "enabled": False, "params": {"hist_min": 0, "hist_max": 255}})

    print(f"\n{'FAILED: ' + str(_fail) if _fail else 'all P4 filter checks passed'}")
    sys.exit(1 if _fail else 0)


if __name__ == "__main__":
    main()
