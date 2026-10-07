#!/usr/bin/env python3
"""P12 validation: the small visual fixes.

  1. The script editor's caret is visible (it was black on a dark editor).
  2. The histogram threshold highlight is BELOW the threshold line.
  3. The gear is a real gear, and the dialog closes on a backdrop click.
  4. Each filter has its OWN gear; Filter Order and Histogram have their own.
  5. "Refresh Camera" sits next to Load on one line.
  6. The recording picker shows a greyed placeholder.
  7. The stream never grows past the viewport height, and the right-hand tab
     column takes up the width the camera gives up.
  8. Saving one filter's defaults does not delete the others.

Run: python3 tools/phase12_polish_check.py [base_url]
"""
import json
import sys
import urllib.error
import urllib.request

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
_checks = 0
_failed = []


def check(name, cond, info=""):
    global _checks
    _checks += 1
    if not cond:
        print(f"FAIL: {name} {info}")
        _failed.append(name)
    else:
        print(f"ok: {name}")


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, method=method,
                                 headers={"Content-Type": "application/json"}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return {"error": exc.read().decode()}


def pixels(page, selector):
    return page.evaluate("""(sel) => {
        const c = document.querySelector(sel);
        const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
        let above = 0, below = 0;
        const W = c.width, H = c.height;
        for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
            const i = (y * W + x) * 4;
            if (d[i + 3] < 12) continue;
            // the highlight is a translucent wash over the plot
            if (d[i] > 60 && d[i + 2] < 120 && d[i] > d[i + 2] + 30) {
                if (y < H / 2) above++; else below++;
            }
        }
        return { above, below, H };
    }""", selector)


def main():
    cfg_before = api("GET", "/api/config")
    filters_before = {f["name"]: (f["enabled"], dict(f["params"]))
                      for f in api("GET", "/api/filters")["filters"]}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        errors = []

        # ── 1. the caret ──
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        # Sections start closed (they are remembered per session); open them as they appear.
        page.add_init_script('new MutationObserver(() => document.querySelectorAll("details.collapsible:not([open])").forEach(d => d.open = true)).observe(document, {childList: true, subtree: true})')
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(BASE, wait_until="domcontentloaded")
        page.click('.tab[data-tab="scripts"]')
        page.wait_for_selector("#scripts-editor-pane .CodeMirror", timeout=10000)
        page.click("#scripts-editor-pane .CodeMirror")
        page.keyboard.press("End")
        page.wait_for_timeout(200)
        caret = page.evaluate("""() => {
            const c = document.querySelector('.CodeMirror-cursor');
            if (!c) return null;
            const s = getComputedStyle(c);
            return { border: s.borderLeftWidth, color: s.borderLeftColor };
        }""")
        check("script editor has a caret element", caret is not None, str(caret))
        if caret:
            lum = caret["color"].replace("rgb(", "").split(",")[0]
            check("the caret is light, not black on a dark editor", float(lum) > 140,
                  f"caret colour {caret['color']}")
        page.close()

        # ── 2. histogram highlight is below the line ──
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        # Sections start closed (they are remembered per session); open them as they appear.
        page.add_init_script('new MutationObserver(() => document.querySelectorAll("details.collapsible:not([open])").forEach(d => d.open = true)).observe(document, {childList: true, subtree: true})')
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE, wait_until="domcontentloaded")
        page.click('.mini-tab[data-pane="trackers"]')
        page.wait_for_timeout(600)
        arr = page.locator('#trackers-list .pane-item', has_text="test")
        if arr.count():
            arr.first.click()
            page.wait_for_timeout(1200)
        # P13: this assertion used to demand the wash sit BELOW the line, which
        # was simply the bug encoded as a test. The wash must cover the half
        # that actually triggers:
        #     normal   (active = grey > threshold) -> ABOVE the line
        #     inverted (active = grey < threshold) -> BELOW the line
        # so the expectation depends on the tracker's own `inverted` flag, and
        # the line is read from the threshold rather than assumed to be the
        # canvas midpoint.
        mid = page.evaluate("""() => {
            const c = document.getElementById('trk-history');
            if (!c) return null;
            const H = c.height, dpr = window.devicePixelRatio || 1;
            const d = c.getContext('2d').getImageData(0, 0, c.width, H).data;
            const th = +document.getElementById('trk-thresh').value;
            const cssH = c._cssH || c.height;
            const line = (cssH - (th / 255) * cssH) * dpr;
            let above = 0, below = 0;
            for (let i = 0; i < d.length; i += 4) {
                const [r, g, b, a] = [d[i], d[i + 1], d[i + 2], d[i + 3]];
                if (a < 20) continue;
                // The wash is a 16%-alpha fill: orange when not inverted, blue
                // when inverted. Both are DIM. The trace is drawn in #4af at
                // full alpha, which is a near-pure (68,170,255) — so it must be
                // excluded, or a "blue above / blue below" count is really
                // counting the trace and says nothing about the wash. The red
                // threshold line is orange-dominant too, so skip its rows.
                const orangeWash = r > 90 && g > 60 && b < r - 25;
                const blueWash = b > 40 && b > r + 12 && b < 200;
                if (!orangeWash && !blueWash) continue;
                const y = Math.floor((i / 4) / c.width);
                if (Math.abs(y - line) < 3) continue;
                if (y < line) above++; else below++;
            }
            return {above, below, line,
                    inverted: !!document.getElementById('trk-inv').checked};
        }""")
        if mid and mid["above"] + mid["below"] > 100:
            # The expected side is whichever half the flag says is triggering.
            want = "below" if mid["inverted"] else "above"
            got = mid["above"] > mid["below"] * 3 and "above" or (
                mid["below"] > mid["above"] * 3 and "below" or "split")
            check(f"array threshold wash is {want.upper()} the line, not the other half",
                  got == want,
                  f"above={mid['above']} below={mid['below']} "
                  f"inverted={mid['inverted']} got={got}")
        else:
            check("array threshold wash matches the inverted flag", False,
                  f"no wash found: {mid}")
        # Back to Filters: the gear checks below need that pane's cards visible,
        # and an inactive mini-pane is display:none.
        page.click('.mini-tab[data-pane="filters"]')
        page.wait_for_timeout(700)
        # ── 4. per-filter gears ──
        n_gears = page.locator(".filter-card .filter-gear").count()
        n_cards = page.locator(".filter-card").count()
        check("every filter card has its own gear", n_gears == n_cards,
              f"{n_gears} gears / {n_cards} cards")
        check("Filter Order has its own gear",
              page.locator('.section-gear[data-pane="filterorder"]').count() == 1)
        # P20: the Histogram is no longer a section of its own — it moved INSIDE
        # the Filters group, so it has no section gear and no separate header.
        # Asserting a histogram section gear would demand the old layout back.
        check("the Histogram no longer has its own section gear",
              page.locator('.section-gear[data-pane="histogram"]').count() == 0)
        check("the Histogram lives inside the Filters group",
              page.evaluate("""() => {
                const c = document.getElementById('hist-canvas');
                const fs = c && c.closest('fieldset');
                if (!fs) return false;
                const lg = fs.querySelector('legend');
                if (lg) return lg.textContent.trim() === 'Filters';
                const sum = fs.closest('details') &&
                            fs.closest('details').querySelector('summary');
                return !!sum && sum.textContent.replace(/[+−]/g, '').trim() === 'Filters';
              }"""))
        check("no single whole-pane filters gear remains",
              page.locator('.pane-gear[data-pane="filters"]').count() == 0)

        # a per-filter gear opens only that filter
        first = page.locator(".filter-card .filter-gear").first
        fname = first.get_attribute("data-filter")
        first.click()
        page.wait_for_selector("#settings-dialog[open]", timeout=5000)
        title = page.inner_text("#settings-title")
        check("a filter gear opens that filter's dialog",
              fname is not None and fname.split("_")[0] in title.lower().replace(" ", "_"),
              f"gear={fname} title={title!r}")
        check("the filter dialog is scoped to one filter",
              0 < page.locator("#settings-body [data-setting]").count() <= 6,
              str(page.locator("#settings-body [data-setting]").count()))

        # ── 3. backdrop click closes ──
        box = page.locator("#settings-dialog").bounding_box()
        page.mouse.click(box["x"] + 4, box["y"] + 4)
        page.wait_for_timeout(300)
        check("clicking the backdrop closes the dialog",
              not page.evaluate("() => document.getElementById('settings-dialog').open"))

        # ── 8. saving one filter does not delete the others ──
        # The invariant is "saving X does not REMOVE anything", not "every
        # filter has an entry" — filters that were never saved have no entry to
        # preserve, and demanding one would be asserting a migration.
        names = [page.locator(".filter-card .filter-gear").nth(i).get_attribute("data-filter")
                 for i in range(n_gears)]
        seed = api("GET", "/api/config").get("filters", {}).get("filters", {}) or {}
        others = [n for n in names if n in seed and n not in names[:2]]
        for name in names[:2]:
            if page.evaluate("() => document.getElementById('settings-dialog').open"):
                page.click("#settings-close")
                page.wait_for_timeout(200)
            page.locator(f'.filter-gear[data-filter="{name}"]').first.click()
            page.wait_for_selector("#settings-dialog[open]", timeout=5000)
            page.click("#settings-save")
            page.wait_for_function(
                "() => document.getElementById('settings-status').textContent.includes('startup default')",
                timeout=5000)
            saved = api("GET", "/api/config").get("filters", {}).get("filters", {}) or {}
            check(f"saving {name} added it and kept every other saved filter",
                  name in saved and set(others) <= set(saved),
                  f"before {sorted(seed)} after {sorted(saved)}")
        page.close()
        # ── 5, 6, 7. layout + placeholder ──
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        # Sections start closed (they are remembered per session); open them as they appear.
        page.add_init_script('new MutationObserver(() => document.querySelectorAll("details.collapsible:not([open])").forEach(d => d.open = true)).observe(document, {childList: true, subtree: true})')
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE, wait_until="domcontentloaded")
        page.click('.mini-tab[data-pane="camera"]')
        page.wait_for_timeout(1200)
        # P19: the recording picker and Load moved into the camera bar, so the
        # pane's only control is Refresh Camera. "Same row as Load" described a
        # pairing that no longer exists; what matters now is that Refresh Camera
        # is a single-line button inside the pane's transport row.
        transport = page.evaluate("""() => {
            const refresh = document.getElementById('btn-restart-camera');
            const r2 = refresh.getBoundingClientRect();
            return { oneLine: r2.height < 32, h: r2.height,
                     inTransport: refresh.closest('#transport') !== null,
                     text: refresh.textContent.trim(),
                     siblings: [...document.getElementById('transport').children]
                        .map(e => e.id).filter(Boolean)};
        }""")
        check("Refresh Camera is on one line", transport["oneLine"], str(transport))
        check("Refresh Camera lives in the transport row", transport["inTransport"], str(transport))
        check("Refresh Camera is the Camera pane's only control",
              transport["siblings"] == ["btn-restart-camera"], str(transport["siblings"]))
        ph = page.evaluate("""() => {
            const o = document.querySelector('#video-select option[value=""]');
            if (!o) return null;
            const s = getComputedStyle(o);
            return { text: o.textContent, color: s.color, italic: s.fontStyle,
                     disabled: o.disabled, selected: o.selected };
        }""")
        check("recording picker has a placeholder", ph is not None, str(ph))
        if ph:
            lum = ph["color"].replace("rgb(", "").split(",")[0]
            check("the placeholder is greyed out", float(lum) < 170, ph["color"])
            check("the placeholder is the selected entry", ph["selected"], str(ph))

        # ── 7. height-aware layout ──
        for height in (1000, 700, 560):
            page.set_viewport_size({"width": 1600, "height": height})
            page.wait_for_timeout(500)
            fit = page.evaluate("""() => {
                const s = document.getElementById('stream-container').getBoundingClientRect();
                const panes = document.getElementById('mini-panes').getBoundingClientRect();
                return { bottom: s.bottom, panesWidth: panes.width, vh: window.innerHeight };
            }""")
            check(f"the camera fits the {height}px window height",
                  fit["bottom"] <= fit["vh"] + 1,
                  f"stream bottom {fit['bottom']:.0f} vs viewport {fit['vh']}")
            check(f"the tab column still has room at {height}px",
                  fit["panesWidth"] > 300, f"tab column {fit['panesWidth']:.0f}px")
        page.set_viewport_size({"width": 1600, "height": 1000})
        page.wait_for_timeout(400)
        wide = page.evaluate("""() => {
            const s = document.getElementById('stream-container').getBoundingClientRect();
            return { w: s.width, h: s.height };
        }""")
        check("the camera keeps its aspect ratio on a tall window",
              abs(wide["w"] / max(1, wide["h"]) - 1936 / 1216) < 0.06,
              f"{wide['w']:.0f}x{wide['h']:.0f} = {wide['w']/max(1, wide['h']):.3f}")

        # The camera must not resize when the FPS text changes width. The FPS
        # bar is a normal-flow sibling of the stream inside a fit-content grid
        # column, so a wider reading ("85.8" -> "100.0") used to widen the
        # column and with it the camera. Drive the text directly and compare.
        def width_with_fps(text):
            page.evaluate("""(t) => {
                const el = document.getElementById('fps-val') || document.getElementById('ov-fps');
                if (el) el.textContent = t;
            }""", text)
            page.wait_for_timeout(250)
            return page.evaluate(
                "() => document.getElementById('stream-container').getBoundingClientRect().width")

        w_narrow = width_with_fps("8.8")
        w_wide = width_with_fps("100.0")
        w_longer = width_with_fps("1000.0")
        check("camera width is independent of the FPS text width",
              abs(w_narrow - w_wide) < 1.0 and abs(w_wide - w_longer) < 1.0,
              f"8.8 -> {w_narrow:.1f}px, 100.0 -> {w_wide:.1f}px, 1000.0 -> {w_longer:.1f}px")

        check("no page errors during the whole run", not errors, "; ".join(errors[:3]))
        browser.close()

    api("POST", "/api/config", cfg_before)
    for name, (enabled, params) in filters_before.items():
        api("POST", "/api/filters/set", {"name": name, "enabled": enabled, "params": params})
    print(f"\n{_checks - len(_failed)}/{_checks} passed")
    if _failed:
        print("failed: " + ", ".join(_failed))
        sys.exit(1)


if __name__ == "__main__":
    main()