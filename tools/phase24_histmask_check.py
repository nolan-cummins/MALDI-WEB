#!/usr/bin/env python3
"""P24: the Histogram Mask card is the single source of truth for the mask range.

The plot used to have its own Min/Max spin boxes and an "Apply Range Mask"
checkbox — three controls for one filter, two of which could silently disagree
with the card. All three are gone; the card owns the values and the plot reads
them.

This drives the real drag on the canvas and asserts the value lands in the CARD
and on the SERVER. Asserting the plot against itself would pass on the old,
broken arrangement, so every check reads the card or /api/filters, never the
plot's own state.
"""
import json
import sys
import urllib.request

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8765"
_failed: list[str] = []


def check(name, cond, info=""):
    if cond:
        print(f"ok: {name}")
    else:
        print(f"FAIL: {name} {info}")
        _failed.append(name)


def server_filters():
    with urllib.request.urlopen(BASE + "/api/filters", timeout=15) as r:
        return json.loads(r.read().decode())


def hist_mask():
    for f in server_filters()["filters"]:
        if f["name"] == "histogram_mask":
            return f
    return {}


CARD = '.filter-card[data-name="histogram_mask"]'


def card_range(page):
    return page.evaluate(f"""() => {{
        const c = document.querySelector('{CARD}');
        return [+c.querySelector('[data-p="hist_min"]').value,
                +c.querySelector('[data-p="hist_max"]').value];
    }}""")


def main():
    with sync_playwright() as pw:
        b = pw.chromium.launch(args=["--no-sandbox"])
        page = b.new_page(viewport={"width": 1500, "height": 1100})
        # Sections start closed (they are remembered per session); open them as they appear.
        page.add_init_script('new MutationObserver(() => document.querySelectorAll("details.collapsible:not([open])").forEach(d => d.open = true)).observe(document, {childList: true, subtree: true})')
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE + "/", wait_until="networkidle")
        page.wait_for_timeout(2500)
        page.click('.mini-tab[data-pane="filters"]')
        page.wait_for_timeout(1200)

        # --- the duplicates are gone ---------------------------------------
        gone = page.evaluate(
            """() => ['hist-min','hist-max','hist-mask-enable']
                 .filter(i => document.getElementById(i))""")
        check("the duplicate Min/Max inputs and Apply Range Mask are gone",
              not gone, str(gone))
        check("the histogram plot still exists", page.locator("#hist-canvas").count() == 1)
        # P24: the last dropdown is gone. The plot used to sit in its own
        # collapsible section with a +/- header of its own, duplicating the card's
        # collapse control. Asserting only that the plot "exists" passed while
        # that wrapper was still present, which is what the first pass did.
        check("the plot's own collapsible dropdown is gone",
              page.evaluate("""() => !document.getElementById('hist-header')
                                     && !document.getElementById('hist-body')"""))
        check("the plot is mounted INSIDE the Histogram Mask card",
              page.evaluate("""() => !!document.querySelector(
                '.filter-card[data-name="histogram_mask"] #hist-canvas')"""))
        check("the plot is below the card's Min/Max inputs",
              page.evaluate("""() => {
                const card = document.querySelector('.filter-card[data-name="histogram_mask"]');
                const canvas = card && card.querySelector('#hist-canvas');
                const lo = card && card.querySelector('[data-p="hist_min"]');
                if (!canvas || !lo) return false;
                return canvas.getBoundingClientRect().top > lo.getBoundingClientRect().bottom;
              }"""))
        # A re-render replaces the whole card list, so the canvas must be
        # re-parented rather than re-created, or it is destroyed on every redraw.
        page.evaluate("""() => { document.getElementById('hist-canvas').__probe = 'kept'; }""")
        page.wait_for_timeout(400)
        page.locator(f'{CARD} [data-p="hist_min"]').fill("66")
        page.dispatch_event(f'{CARD} [data-p="hist_min"]', "change")
        page.wait_for_timeout(1500)
        check("the canvas survives a card re-render",
              page.evaluate("() => document.getElementById('hist-canvas').__probe === 'kept'"))
        check("the canvas is back in the card after a re-render",
              page.evaluate("""() => !!document.querySelector(
                '.filter-card[data-name="histogram_mask"] #hist-canvas')"""))
        check("the plot sits inside the Filters group",
              page.evaluate("""() => {
                const c = document.getElementById('hist-canvas');
                const fs = c && c.closest('fieldset');
                if (!fs) return false;
                const lg = fs.querySelector('legend');
                if (lg) return lg.textContent.trim() === 'Filters';
                // The collapsible wrapper moves the <legend> into a <summary>
                // and removes it (app.js: the legend becomes the section title),
                // so the group is identified by that summary instead.
                const d = fs.closest('details');
                const sum = d && d.querySelector('summary');
                return !!sum && sum.textContent.trim() === 'Filters';
              }"""))

        # --- one enable control -------------------------------------------
        enables = page.evaluate(
            f"""() => document.querySelectorAll(
                  '{CARD} .fc-enable, #hist-mask-enable').length""")
        check("exactly one enable control for the mask", enables == 1, str(enables))

        # --- dragging the plot writes the CARD and the SERVER --------------
        # The plot now lives INSIDE the card, which puts it much further down the
        # pane than the old standalone section did — around y=1260 rather than
        # y=950, i.e. below the fold in a 1100px viewport. A mouse drag at an
        # off-screen y silently does nothing, which is indistinguishable from a
        # broken handler. Scroll it in and confirm it is really on screen first.
        page.locator("#hist-canvas").scroll_into_view_if_needed()
        page.wait_for_timeout(500)
        check("the plot is on screen before dragging",
              page.evaluate("""() => {
                const r = document.getElementById('hist-canvas').getBoundingClientRect();
                return r.top >= 0 && r.bottom <= window.innerHeight
                       && r.left >= 0 && r.right <= window.innerWidth;
              }"""))
        before = card_range(page)
        box = page.locator("#hist-canvas").bounding_box()
        y = box["y"] + box["height"] / 2
        # The handle sits wherever the CURRENT max is, not at the right edge.
        # Grabbing the edge only works when max happens to be 255; with a value
        # restored by an earlier check (e.g. 159) the drag starts in empty space,
        # captures nothing, and fails for a reason unrelated to the code.
        #
        # The end point must also DIFFER from the start. An earlier version
        # dragged to 45% of the width, which is exactly where a restored value of
        # ~115 already sat: the drag worked perfectly and finished where it
        # began, so the check reported a failure that was an artefact of its own
        # target rather than a defect in the code.
        # At max == 255 the handle sits on the canvas's exact right edge, and
        # elementFromPoint there resolves to the containing DIV, not the canvas,
        # so the pointerdown never lands and the drag is a silent no-op. Nudge 1px
        # inside, which is still well within the +/-7 handle tolerance.
        start = box["x"] + box["width"] * (before[1] / 255.0) - 1
        end_frac = 0.30 if before[1] / 255.0 > 0.5 else 0.80
        page.mouse.move(start, y)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] * end_frac, y, steps=8)
        page.wait_for_timeout(250)
        page.mouse.up()
        page.wait_for_timeout(1300)

        after = card_range(page)
        check("dragging the plot moved the card's value", after[1] != before[1],
              f"{before} -> {after}")
        srv = hist_mask()
        check("the server received the dragged value",
              srv["params"]["hist_max"] == after[1],
              f"server {srv['params']['hist_max']} vs card {after[1]}")
        check("the drag landed in the 0..255 range",
              0 < after[1] < 255, str(after[1]))

        # --- the card's checkbox is what enables the filter ----------------
        was_on = hist_mask()["enabled"]
        page.locator(f"{CARD} .fc-enable").click()
        page.wait_for_timeout(1300)
        check("the card's checkbox enables the filter",
              hist_mask()["enabled"] is not was_on, str(hist_mask()["enabled"]))
        # restore
        page.locator(f"{CARD} .fc-enable").click()
        page.wait_for_timeout(1000)

        # --- typing in the card reaches the server -------------------------
        lo = page.locator(f'{CARD} [data-p="hist_min"]')
        lo.fill("20")
        page.dispatch_event(f'{CARD} [data-p="hist_min"]', "change")
        page.wait_for_timeout(1200)
        check("typing in the card reaches the filter",
              hist_mask()["params"]["hist_min"] == 20,
              str(hist_mask()["params"]["hist_min"]))
        # restore
        lo.fill(str(before[0]))
        page.dispatch_event(f'{CARD} [data-p="hist_min"]', "change")
        page.wait_for_timeout(900)

        # --- ROI scope: greyed with no ROI, live with one, honest after clear ---
        # This was the one thing I could not confirm from a screenshot, and it was
        # broken: clearing the ROI re-rendered the cards BEFORE the server calls
        # settled, so every "ROI only" box came back checked and greyed out for a
        # filter the server had already put back to global. The UI claimed scoping
        # that no longer existed.
        #
        # NOTE the selector: `.fc-scope-box`, not `input[type=checkbox]`. A card's
        # FIRST checkbox is its ON/OFF enable toggle, so probing by type silently
        # measures the wrong control and reports the scope switch as never
        # disabled.
        SCOPES = ("() => [...document.querySelectorAll('#filter-cards .fc-scope-box')]"
                  ".map(cb => ({disabled: cb.disabled, checked: cb.checked}))")
        page.click("#btn-hist-clear")
        page.wait_for_timeout(1500)
        off = page.evaluate(SCOPES)
        check("scope switches are greyed out with no ROI",
              len(off) > 0 and all(x["disabled"] for x in off), str(off[:2]))
        check("roi-state reads No ROI", page.inner_text("#roi-state").strip() == "No ROI",
              page.inner_text("#roi-state"))

        # Set ROI is a two-step gesture: click, then drag a rectangle on the
        # stream. Clicking the button alone changes nothing, which is why an
        # earlier probe reported the button as broken.
        page.click("#btn-hist-roi")
        page.wait_for_timeout(500)
        sbox = page.locator("#stream-container").bounding_box()
        page.mouse.move(sbox["x"] + sbox["width"] * 0.35, sbox["y"] + sbox["height"] * 0.35)
        page.mouse.down()
        page.mouse.move(sbox["x"] + sbox["width"] * 0.65, sbox["y"] + sbox["height"] * 0.65,
                        steps=10)
        page.mouse.up()
        page.wait_for_timeout(1800)
        on = page.evaluate(SCOPES)
        check("drawing an ROI enables the scope switches",
              len(on) > 0 and not any(x["disabled"] for x in on), str(on[:2]))
        check("roi-state shows the bounds",
              page.inner_text("#roi-state").strip().startswith("ROI"),
              page.inner_text("#roi-state"))

        page.locator("#filter-cards .fc-scope-box").first.check()
        page.wait_for_timeout(1300)
        scopes = page.evaluate("""async () => {
            const d = await (await fetch('/api/filters')).json();
            return (d.filters || d).map(f => f.name + ':' + f.scope);
        }""")
        check("checking a scope box reaches the server",
              any(s.endswith(":roi") for s in scopes), str(scopes[:3]))

        page.click("#btn-hist-clear")
        page.wait_for_timeout(2500)
        cleared = page.evaluate(SCOPES)
        check("clearing the ROI greys the switches again",
              all(x["disabled"] for x in cleared), str(cleared[:2]))
        check("clearing unchecks the box, so the UI does not claim a scope that is gone",
              not any(x["checked"] for x in cleared), str(cleared[:2]))
        scopes2 = page.evaluate("""async () => {
            const d = await (await fetch('/api/filters')).json();
            return (d.filters || d).map(f => f.name + ':' + f.scope);
        }""")
        check("the server also put every filter back to global",
              not any(s.endswith(":roi") for s in scopes2), str(scopes2[:3]))

        check("no uncaught page errors", not errors, str(errors[:2]))
        b.close()

    print(f"\n{'FAILED: ' + ', '.join(_failed) if _failed else 'all P24 histogram-mask checks passed'}")
    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()
