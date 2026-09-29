#!/usr/bin/env python3
"""P5F browser validation: recordings dropdown populated; icon buttons bare and centered.

Behavioral, not source-grep: asserts computed geometry from a real layout. The prior
failure mode was static string checks passing while the feature was entirely broken.

Runs under system python3 (Playwright is a testing tool, never a project dependency).
Exits non-zero if any assertion fails.
"""
import json
import sys
import urllib.request

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
_ICON_IDS = ["btn-video-toggle", "btn-video-restart", "btn-camera-live"]

_checks = 0
_failed = []


def check(name, cond, info=""):
    global _checks
    _checks += 1
    if not cond:
        print(f"FAIL: {name} {info}")
        _failed.append(name)
    else:
        print(f"ok: {name} {info}".rstrip())


def main():
    with urllib.request.urlopen(BASE + "/api/recordings", timeout=10) as r:
        expected = json.loads(r.read().decode())
    check("api returns recordings", bool(expected), str(expected))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path="/usr/bin/chromium",
            args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page(viewport={"width": 1500, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console",
                lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(BASE + "/", wait_until="domcontentloaded")
        page.wait_for_selector("#video-select", timeout=10000)
        page.wait_for_timeout(1200)  # let boot's loadRecordings() settle

        # --- F1: dropdown populated from the API ---
        opts = page.eval_on_selector_all(
            "#video-select option", "els => els.map(e => e.value).filter(Boolean)")
        check("dropdown populated on load", len(opts) == len(expected),
              f"{opts} vs {expected}")
        for value in expected:
            check(f"dropdown has {value}", value in opts, str(opts))

        # --- F2a: no .btn chrome on the icon buttons ---
        for bid in _ICON_IDS:
            style = page.evaluate(
                """(id) => { const s = getComputedStyle(document.getElementById(id));
                    return {bg: s.backgroundColor, bw: s.borderTopWidth}; }""", bid)
            check(f"{bid} background transparent",
                  style["bg"] in ("rgba(0, 0, 0, 0)", "transparent"), style["bg"])
            check(f"{bid} no border",
                  float(style["bw"].replace("px", "")) == 0, style["bw"])
            classes = (page.get_attribute(f"#{bid}", "class") or "").split()
            check(f"{bid} no .btn class", "btn" not in classes, str(classes))

        # --- F2b: every icon svg shares one coordinate system ---
        vbs = page.eval_on_selector_all(
            ".btn-icon svg.icon", "els => els.map(e => e.getAttribute('viewBox'))")
        check("all icon svgs have viewBox",
              len(vbs) == 3 and all(vb == "0 0 24 24" for vb in vbs), str(vbs))

        # --- F2c: icon centered within its button, from real layout ---
        for bid in _ICON_IDS:
            g = page.evaluate(
                """(id) => { const b = document.getElementById(id).getBoundingClientRect();
                    const i = document.querySelector('#'+id+' svg.icon').getBoundingClientRect();
                    return {dx: (b.x + b.width/2) - (i.x + i.width/2),
                            dy: (b.y + b.height/2) - (i.y + i.height/2),
                            iw: i.width, ih: i.height}; }""", bid)
            check(f"{bid} icon has size", g["iw"] > 4 and g["ih"] > 4,
                  f'{g["iw"]:.1f}x{g["ih"]:.1f}')
            check(f"{bid} centered horizontally", abs(g["dx"]) <= 1.0, f'dx={g["dx"]:.2f}')
            check(f"{bid} centered vertically", abs(g["dy"]) <= 1.0, f'dy={g["dy"]:.2f}')

        # --- F2d: restart glyph inside its viewBox and vertically centered ---
        bb = page.evaluate(
            """() => { const s = document.getElementById('icon-restart');
                const b = s.getBBox();
                return {x: b.x, y: b.y, w: b.width, h: b.height}; }""")
        check("icon-restart within 0..24",
              bb["x"] >= -0.5 and bb["y"] >= -0.5
              and bb["x"] + bb["w"] <= 24.5 and bb["y"] + bb["h"] <= 24.5, str(bb))
        check("icon-restart vertically centered",
              abs((bb["y"] + bb["h"] / 2) - 12) <= 2.0,
              f'center_y={bb["y"] + bb["h"]/2:.2f}')

        # --- camera-pane reactivation repopulates the dropdown ---
        page.click('.mini-tab[data-pane="filters"]')
        page.click('.mini-tab[data-pane="camera"]')
        page.wait_for_timeout(600)
        opts2 = page.eval_on_selector_all(
            "#video-select option", "els => els.map(e => e.value).filter(Boolean)")
        check("dropdown repopulates on pane revisit", len(opts2) == len(expected), str(opts2))

        check("no page/console errors", not errors, "; ".join(errors[:4]))
        browser.close()

    print(f"\n{_checks - len(_failed)}/{_checks} checks passed")
    if _failed:
        sys.exit(1)


if __name__ == "__main__":
    main()


