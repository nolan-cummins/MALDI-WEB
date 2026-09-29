#!/usr/bin/env python3
"""P8 browser leg: the histogram spin boxes and the live drag, behaviourally.

Covers what the source-level check cannot: that typing into a spin box actually
reaches the filter, and that dragging the Min handle updates the filter *while
the button is still down* rather than only on release.

Run: python3 tools/phase8_browser_check.py [base_url]
"""
import json
import sys
import urllib.request

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
_checks = 0


def check(name, cond, info=""):
    global _checks
    _checks += 1
    if not cond:
        print(f"FAIL: {name} {info}")
        sys.exit(1)
    print(f"ok: {name}")


def filters():
    with urllib.request.urlopen(BASE + "/api/filters", timeout=15) as r:
        return {f["name"]: f for f in json.loads(r.read())["filters"]}


def set_filter(name, enabled, params):
    r = urllib.request.Request(
        BASE + "/api/filters/set", method="POST",
        headers={"Content-Type": "application/json"},
        data=json.dumps({"name": name, "enabled": enabled, "params": params}).encode())
    urllib.request.urlopen(r, timeout=15).read()


def clean_state():
    for name in ("histogram_mask", "frame_diff", "log_transform"):
        f = filters()[name]
        set_filter(name, False, {p["key"]: p["default"] for p in f["params_schema"]})


def main():
    clean_state()
    with sync_playwright() as pw:
        br = pw.chromium.launch(executable_path="/usr/bin/chromium",
                                args=["--no-sandbox"], headless=True)
        pg = br.new_page(viewport={"width": 1600, "height": 1000})
        errs = []
        pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
        pg.on("pageerror", lambda e: errs.append(str(e)))

        pg.goto(BASE, wait_until="domcontentloaded")
        pg.wait_for_selector('button.mini-tab[data-pane="filters"]',
                             state="attached", timeout=20000)
        pg.click('button.mini-tab[data-pane="filters"]')
        pg.wait_for_selector("#hist-canvas", state="visible", timeout=20000)
        pg.wait_for_timeout(600)

        # ── H2: spin boxes reach the filter without any canvas drag ─────────
        pg.check('.filter-card[data-name="histogram_mask"] .fc-enable')
        pg.fill('.filter-card[data-name="histogram_mask"] [data-p="hist_min"]', "70")
        pg.fill('.filter-card[data-name="histogram_mask"] [data-p="hist_max"]', "150")
        pg.dispatch_event('.filter-card[data-name="histogram_mask"] [data-p="hist_max"]', "change")
        pg.wait_for_timeout(400)
        p = filters()["histogram_mask"]["params"]
        check("H2 spinbox min reached filter", p["hist_min"] == 70, str(p))
        check("H2 spinbox max reached filter", p["hist_max"] == 150, str(p))

        pg.check('#filter-cards .filter-card[data-name="frame_diff"] .fc-enable')
        pg.fill('#filter-cards .filter-card[data-name="frame_diff"] [data-p="delta"]', "5")
        pg.dispatch_event('#filter-cards .filter-card[data-name="frame_diff"] [data-p="delta"]', "change")
        pg.fill('#filter-cards .filter-card[data-name="frame_diff"] [data-p="threshold"]', "55")
        pg.dispatch_event('#filter-cards .filter-card[data-name="frame_diff"] [data-p="threshold"]', "change")
        pg.wait_for_timeout(400)
        fp = filters()["frame_diff"]["params"]
        check("H2 frame-diff delta reached filter", fp["delta"] == 5, str(fp))
        check("H2 frame-diff threshold reached filter", fp["threshold"] == 55, str(fp))
        pg.uncheck('#filter-cards .filter-card[data-name="frame_diff"] .fc-enable')
        pg.wait_for_timeout(300)

        # ── H1: the drag updates the filter before release ──────────────────
        # The canvas sits below the fold; without this the synthetic pointer
        # lands outside the viewport and the drag silently does nothing.
        pg.query_selector("#hist-canvas").scroll_into_view_if_needed()
        pg.wait_for_timeout(300)
        box = pg.query_selector("#hist-canvas").bounding_box()
        y = box["y"] + box["height"] / 2
        x_for = lambda v: box["x"] + box["width"] * (v / 255)   # noqa: E731

        pg.mouse.move(x_for(70), y)
        pg.mouse.down()
        seen = []
        for v in (100, 130, 160, 190):
            pg.mouse.move(x_for(v), y)
            pg.wait_for_timeout(120)
            seen.append(filters()["histogram_mask"]["params"]["hist_min"])
        pg.mouse.up()
        pg.wait_for_timeout(250)

        check("H1 drag applied mid-motion (not only on release)",
              len(set(seen)) >= 3, f"samples={seen}")
        check("H1 drag tracked the cursor", seen == sorted(seen), f"samples={seen}")
        # The Min handle is clamped to Max-1, and hist_max is still 150 from the
        # spin-box leg above, so the correct resting value is 149, not 190.
        final = filters()["histogram_mask"]["params"]
        expected = min(190, final["hist_max"] - 1)
        check("H1 final value committed", final["hist_min"] == expected,
              f"got {final['hist_min']}, expected {expected}")
        check("H1 min stays below max", final["hist_min"] < final["hist_max"])
        check("H1 DOM agrees with server",
              int(pg.input_value('.filter-card[data-name="histogram_mask"] [data-p="hist_min"]')) == final["hist_min"],
              f"dom={pg.input_value('.filter-card[data-name="histogram_mask"] [data-p="hist_min"]')} server={final['hist_min']}")

        check("no console errors", not errs, str(errs))
        br.close()

    clean_state()
    print(f"\n{_checks} checks passed")


if __name__ == "__main__":
    main()
