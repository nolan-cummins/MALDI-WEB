#!/usr/bin/env python3
"""P4 real-gesture browser checks for the filter/histogram fixes.

Static source checks cannot prove the two behavioural fixes:
  - editing a filter param must not rebuild the card under the cursor
  - dragging the histogram min/max must not POST on every pointermove
So drive real gestures with Playwright and count actual network requests.
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8765"
# Mirrors HIST_LIVE_APPLY_MS in static/app.js. Keep in step: it is the throttle
# the drag-rate assertion below is budgeted against.
HIST_LIVE_APPLY_MS = 60
_failures = []


def check(name, cond, info=""):
    if cond:
        print(f"ok: {name}")
    else:
        print(f"FAIL: {name} {info}")
        _failures.append(name)


def api(path, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, method=method, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def hist_box(page):
    page.eval_on_selector("#hist-canvas", "el => el.scrollIntoView({block:'center'})")
    page.wait_for_timeout(120)
    return page.eval_on_selector("#hist-canvas", """el => {
        const r = el.getBoundingClientRect();
        return {x: r.x, y: r.y, w: r.width, h: r.height};
    }""")


def main():
    print("== P4 browser checks ==")
    posts = {"set": 0, "order": 0}
    errors = []

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1500, "height": 950})
        # Sections start closed (they are remembered per session); open them as they appear.
        page.add_init_script('new MutationObserver(() => document.querySelectorAll("details.collapsible:not([open])").forEach(d => d.open = true)).observe(document, {childList: true, subtree: true})')
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("request", lambda r: (
            posts.__setitem__("set", posts["set"] + 1)
            if r.method == "POST" and r.url.endswith("/api/filters/set") else None,
            posts.__setitem__("order", posts["order"] + 1)
            if r.method == "POST" and r.url.endswith("/api/filters/order") else None))

        page.goto(BASE + "/", wait_until="load")
        page.wait_for_timeout(600)
        page.click('button.mini-tab[data-pane="filters"]')
        page.wait_for_timeout(500)

        # ── 1. filter param edit keeps focus (no DOM rebuild) ──
        sel = '#filter-cards .filter-card[data-name="gaussian"] input[data-p="sigma"]'
        page.eval_on_selector("#filter-cards", "el => el.scrollIntoView({block:'center'})")
        page.wait_for_timeout(120)
        check("filter card present", page.locator(sel).count() == 1)
        page.click(sel)
        page.keyboard.press("Control+a")
        page.keyboard.type("2.5")
        page.wait_for_timeout(200)
        still_focused = page.evaluate(
            "id => document.activeElement === document.querySelector(id)", sel)
        check("focus survives param edit", still_focused,
              page.evaluate("id => document.activeElement?.outerHTML?.slice(0,90)",
                            sel))
        page.keyboard.press("Tab")   # fires change
        page.wait_for_timeout(500)
        persisted = api("/api/filters")[1]
        check("filters reachable after edit", "filters" in persisted, str(persisted)[:80])
        sigma = next(f for f in api("/api/filters")[1]["filters"]
                     if f["name"] == "gaussian")["params"]["sigma"]
        check("param value persisted", float(sigma) == 2.5, f"sigma={sigma}")
        val_after = page.locator(sel).input_value()
        check("param input not reverted", abs(float(val_after) - 2.5) < 1e-6, val_after)

        # ── 2. histogram drag: no POST while moving, exactly one on release ──
        # Start from a non-zero min so there is room to drag left; dragging
        # from 0 would clamp at 0 and prove nothing about the gesture.
        api("/api/filters/set", "POST", {"name": "histogram_mask", "enabled": False,
                                         "params": {"hist_min": 80, "hist_max": 255}})
        page.reload(wait_until="load")
        page.wait_for_timeout(500)
        page.click('button.mini-tab[data-pane="filters"]')
        page.wait_for_timeout(600)

        box = hist_box(page)
        start_val = int(page.locator('.filter-card[data-name="histogram_mask"] [data-p="hist_min"]').input_value())
        check("drag: seeded min is non-zero", start_val == 80, f"got {start_val}")
        posts["set"] = 0
        # grab the min handle (within 7px of its drawn x) and move left
        x0 = box["x"] + (start_val / 255.0) * box["w"]
        y = box["y"] + box["h"] / 2

        # The histogram drag applies live so the mask tracks the cursor, throttled
        # to one POST per HIST_LIVE_APPLY_MS (60 ms). "Zero POSTs during move" was
        # the pre-live-apply contract and is gone; the real guarantee is that the
        # POST *rate* is bounded by the throttle and never tracks the pointermove
        # rate. A dense drag makes the two indistinguishable if the throttle broke:
        # 24 moves over ~480 ms must not produce 24 POSTs.
        # The drag must be driven at a rate above the throttle window. Playwright
        # cannot do that: every mouse step is a separate CDP round trip (~50 ms),
        # so a "fast" scripted drag still lands *inside* the 60 ms window and a
        # correct implementation looks identical to a per-pointermove flood.
        # Dispatching the PointerEvents in-page removes the round-trip floor and
        # produces the 60+ Hz event rate a real mouse generates.
        posts["set"] = 0
        t_move_start = time.monotonic()
        page.evaluate(
            """([x0, x1, y, n]) => {
              const c = document.querySelector('#hist-canvas');
              const realCapture = c.setPointerCapture;
              c.setPointerCapture = () => {};   // synthetic pointerId has no capture
              const ev = (type, x) => new PointerEvent(type, {
                clientX: x, clientY: y, bubbles: true, pointerId: 1,
                pointerType: 'mouse', isPrimary: true,
                buttons: type === 'pointerup' ? 0 : 1,
              });
              c.dispatchEvent(ev('pointerdown', x0));
              for (let i = 1; i <= n; i++) {
                c.dispatchEvent(ev('pointermove', x0 + (x1 - x0) * i / n));
              }
              c.dispatchEvent(ev('pointerup', x1));
              c.setPointerCapture = realCapture;
            }""",
            [x0, x0 - 40, y, 40])
        mid_posts = posts["set"]
        drag_ms = (time.monotonic() - t_move_start) * 1000
        page.wait_for_timeout(600)
        after_posts = posts["set"]
        moves = 40

        # One POST per throttle window, plus the leading edge and the release
        # flush. A per-pointermove regression would land at moves.
        budget = max(3, int(drag_ms / HIST_LIVE_APPLY_MS) + 2)
        check("drag: POSTs throttled, not per-move", mid_posts <= budget,
              f"{mid_posts} POSTs over {drag_ms:.0f} ms / {moves} moves "
              f"(budget {budget})")
        check("drag: total POSTs bounded", after_posts <= mid_posts + 1,
              f"{after_posts} total, {mid_posts} mid-drag")
        check("drag: throttling actually engages", after_posts < moves * 0.5,
              f"{after_posts} POSTs for {moves} high-rate moves")
        new_val = int(page.locator('.filter-card[data-name="histogram_mask"] [data-p="hist_min"]').input_value())
        check("drag: value moved left", new_val < start_val, f"{start_val} -> {new_val}")
        server_mask = next(f for f in api("/api/filters")[1]["filters"]
                           if f["name"] == "histogram_mask")["params"]
        check("drag: server agrees with input", int(server_mask["hist_min"]) == new_val,
              f"srv={server_mask['hist_min']} ui={new_val}")
        check("drag: server max untouched", int(server_mask["hist_max"]) == 255,
              str(server_mask))

        # ── 3. no page errors ──
        check("no page errors", not errors, "; ".join(errors[:3]))

        browser.close()

    # restore the filter we touched so the check is idempotent
    api("/api/filters/set", "POST", {"name": "gaussian", "enabled": False,
                                     "params": {"sigma": 1.0}})
    api("/api/filters/set", "POST", {"name": "histogram_mask", "enabled": False,
                                     "params": {"hist_min": 0, "hist_max": 255}})

    if _failures:
        print(f"\n{len(_failures)} P4 browser check(s) FAILED")
        sys.exit(1)
    print("\nall P4 browser checks passed")


main()
