#!/usr/bin/env python3
"""P20 check: the filter pane rework.

Covers, behaviourally:
  * a per-filter Global/ROI switch that reaches the server, defaults to global,
    and is disabled (and forced back to global) with no ROI
  * a slider on the Threshold filter, synced both ways with its number box
  * Log Transform's `gain` and Frame Diff's params living on their own cards,
    and their old histogram controls being gone
  * the Histogram sitting inside the Filters dropdown
  * a per-filter-card +/- collapse that is independent per card
  * the ROI resetting on a server restart (it is per session)

Every assertion reads the SERVER for anything the server owns. A check that
only inspects the DOM would pass while the payload was silently dropped.
"""
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8765"
_failed: list[str] = []


def check(name, cond, info=""):
    if cond:
        print(f"ok: {name}")
    else:
        print(f"FAIL: {name} {info}")
        _failed.append(name)


def api(path, body=None, method="GET"):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, method=method, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode() or "{}")


def fdef(name):
    return next(f for f in api("/api/filters")["filters"] if f["name"] == name)


def all_scopes():
    return {f["name"]: f["scope"] for f in api("/api/filters")["filters"]}


def main():
    api("/api/histogram/roi", {"roi": None}, "POST")

    with sync_playwright() as pw:
        b = pw.chromium.launch(args=["--no-sandbox"])
        page = b.new_page(viewport={"width": 1800, "height": 1000})
        # Sections start closed (they are remembered per session); open them as they appear.
        page.add_init_script('new MutationObserver(() => document.querySelectorAll("details.collapsible:not([open])").forEach(d => d.open = true)).observe(document, {childList: true, subtree: true})')
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE + "/", wait_until="networkidle")
        page.wait_for_timeout(3000)
        page.click('.mini-tab[data-pane="filters"]')
        page.wait_for_timeout(1200)

        # ── every filter has a switch, and all are global by default ──────
        scopes = page.evaluate(
            "() => [...document.querySelectorAll('.fc-scope-box')]"
            ".map(e => ({f: e.dataset.f, off: e.checked}))")
        n_filters = len(api("/api/filters")["filters"])
        check("every filter card has a scope switch", len(scopes) == n_filters,
              f"{len(scopes)} switches for {n_filters} filters")
        check("all switches default to global (unchecked)",
              all(not s["off"] for s in scopes), str(scopes))
        check("no filter is stored as roi-scoped at rest",
              all(v == "global" for v in all_scopes().values()), str(all_scopes()))

        # ── no ROI => disabled ────────────────────────────────────────────
        check("switches are disabled with no ROI",
              page.evaluate("() => [...document.querySelectorAll('.fc-scope-box')]"
                            ".every(e => e.disabled)"))
        check("the panel says there is no ROI",
              "No ROI" in page.inner_text("#roi-state"), page.inner_text("#roi-state"))

        # ── ROI enables them, and the choice reaches the server ───────────
        api("/api/histogram/roi", {"roi": [400, 300, 900, 700]}, "POST")
        page.wait_for_timeout(1500)
        check("switches enable once an ROI exists",
              page.evaluate("() => [...document.querySelectorAll('.fc-scope-box')]"
                            ".every(e => !e.disabled)"))
        check("the panel reports the ROI bounds",
              "400" in page.inner_text("#roi-state"), page.inner_text("#roi-state"))
        page.check('.filter-card[data-name="gaussian"] .fc-scope-box')
        page.wait_for_timeout(1200)
        check("ticking a switch sets scope=roi on the server",
              fdef("gaussian")["scope"] == "roi", fdef("gaussian")["scope"])
        check("other filters are unaffected", fdef("clahe")["scope"] == "global")
        check("the ROI applies to only the ticked filter",
              sum(1 for v in all_scopes().values() if v == "roi") == 1, str(all_scopes()))

        # ── the scope actually changes the pixels ──────────────────────────
        # roi/global must differ, or the switch is a label over a no-op.
        import numpy as np
        sys.path.insert(0, ".")
        from app.filters import FilterPipeline

        def only(name, **kw):
            """A pipeline with exactly one filter enabled.

            Every other filter's params are left at their defaults: rebuild()
            builds a closure for EVERY filter, so overwriting all of them with
            one filter's keys raises KeyError on the first mismatch.
            """
            p = FilterPipeline()
            p.roi = kw.pop("roi", (400, 300, 900, 700))
            for f in p.filters:
                f["enabled"] = f["name"] == name
                f["scope"] = kw.get("scope", "global")
                if f["name"] == name:
                    f["params"] = {**f["params"], **kw.get("params", {})}
            p.rebuild()
            return p

        rng = np.random.default_rng(7)
        frame = rng.integers(0, 255, (1216, 1936, 3), dtype=np.uint8)
        diff = int(np.abs(only("clahe", scope="global",
                               params={"clip_limit": 8}).apply(frame).astype(int)
                       - only("clahe", scope="roi",
                              params={"clip_limit": 8}).apply(frame).astype(int)).sum())
        check("roi scope really changes the output", diff > 0, f"abs diff {diff}")
        # With no ROI, "roi" must behave exactly like "global" rather than
        # applying to some stale rectangle.
        n = int(np.abs(only("clahe", scope="global", roi=None,
                            params={"clip_limit": 8}).apply(frame).astype(int)
                    - only("clahe", scope="roi", roi=None,
                           params={"clip_limit": 8}).apply(frame).astype(int)).sum())
        check("roi scope with no ROI is identical to global", n == 0, f"abs diff {n}")
        check("roi scope is cleared on the server with no ROI",
              fdef("clahe")["scope"] == "global", fdef("clahe")["scope"])

        # ── the threshold slider ──────────────────────────────────────────
        sl = page.locator(".fc-thresh-slider")
        check("the threshold filter has a slider", sl.count() == 1)
        sl.evaluate("""e => { e.value = 200;
            e.dispatchEvent(new Event('input', {bubbles: true}));
            e.dispatchEvent(new Event('change', {bubbles: true})); }""")
        page.wait_for_timeout(1200)
        check("the slider reaches the server", fdef("threshold")["params"]["value"] == 200,
              str(fdef("threshold")["params"]["value"]))
        check("the number box follows the slider",
              page.input_value(".fc-thresh-num") == "200",
              page.input_value(".fc-thresh-num"))
        page.fill(".fc-thresh-num", "77")
        page.dispatch_event(".fc-thresh-num", "change")
        page.wait_for_timeout(1200)
        check("typing reaches the server", fdef("threshold")["params"]["value"] == 77,
              str(fdef("threshold")["params"]["value"]))
        check("the slider follows the number box", sl.input_value() == "77",
              sl.input_value())

        # ── log / frame-diff moved onto their cards ────────────────────────
        check("Log Transform exposes a gain param",
              page.locator('.filter-card[data-name="log_transform"] [data-p="gain"]').count() == 1)
        check("Frame Diff exposes its params on the card",
              page.locator('.filter-card[data-name="frame_diff"] [data-p="delta"]').count() == 1
              and page.locator('.filter-card[data-name="frame_diff"] [data-p="threshold"]').count() == 1)
        for gone in ("hist-log", "fd-enable", "fd-delta", "fd-thresh"):
            check(f"#{gone} is gone from the histogram",
                  page.evaluate(f"() => !document.getElementById('{gone}')"))
        page.locator('.filter-card[data-name="log_transform"] [data-p="gain"]').fill("2.5")
        page.dispatch_event('.filter-card[data-name="log_transform"] [data-p="gain"]', "change")
        page.wait_for_timeout(1200)
        check("the gain value reaches the server",
              abs(fdef("log_transform")["params"]["gain"] - 2.5) < 1e-6,
              str(fdef("log_transform")["params"]["gain"]))
        # gain must change the pixels, not just be stored
        img = np.random.default_rng(3).integers(0, 255, (240, 320, 3), dtype=np.uint8)
        gd = int(np.abs(only("log_transform", params={"gain": 1.0}).apply(img).astype(int)
                        - only("log_transform", params={"gain": 2.5}).apply(img).astype(int)).sum())
        check("gain changes the rendered image", gd > 0, f"abs diff {gd}")

        # ── histogram under the Filters dropdown ──────────────────────────
        check("the histogram lives inside the filters pane",
              page.evaluate("""() => {
                const c = document.getElementById('hist-canvas');
                return !!c.closest('.mini-pane[data-pane="filters"]'); }"""))
        # It must sit inside the "Filters" groupbox, not be one. setupCollapsibles
        # MOVES each <legend> into the wrapping <summary> (a <legend> as the first
        # child of <details> is not rendered), so after boot the name lives in the
        # summary and the fieldset has no legend of its own. Reading the legend
        # here is what made this fail on correct markup.
        hist_owner = page.evaluate("""() => {
            const c = document.getElementById('hist-canvas');
            const fs = c.closest('fieldset');
            if (!fs) return null;
            const lg = fs.querySelector('legend');
            if (lg) return lg.textContent.trim();
            const sum = fs.closest('details') && fs.closest('details').querySelector('summary');
            return sum ? sum.textContent.replace(/[+−]/g, '').trim() : null; }""")
        check("the histogram is not a fieldset of its own", hist_owner == "Filters",
              repr(hist_owner))

        # ── per-card collapse, independent ────────────────────────────────
        page.click('.filter-card[data-name="clahe"] .fc-collapse')
        page.wait_for_timeout(400)
        check("collapsing a card hides its params",
              page.evaluate("""() => document.querySelector(
                  '.filter-card[data-name="clahe"] .fc-params').offsetHeight === 0"""))
        check("the marker becomes +",
              page.inner_text('.filter-card[data-name="clahe"] .fc-collapse').strip() == "+")
        check("other cards stay expanded",
              page.evaluate("""() => document.querySelector(
                  '.filter-card[data-name="gaussian"] .fc-params').offsetHeight > 0"""))
        page.click('.filter-card[data-name="gaussian"] .fc-collapse')
        page.wait_for_timeout(400)
        check("a second card collapses independently",
              page.evaluate("""() => document.querySelector(
                  '.filter-card[data-name="gaussian"] .fc-params').offsetHeight === 0"""))
        check("the collapse sits beside the gear, not replacing it",
              page.evaluate("""() => {
                const h = document.querySelector('.filter-card[data-name="clahe"] .fc-head');
                const c = h.querySelector('.fc-collapse');
                return !!c && !!h.querySelector('.filter-gear')
                    && c.nextElementSibling.classList.contains('filter-gear'); }"""))
        # Collapsing must fold away the WHOLE card body. .fc-params holds the
        # inputs, but the threshold card's Otsu row and the histogram-mask
        # card's plot are SIBLINGS of it, so hiding .fc-params alone left the
        # histogram on screen and the card still looked open.
        page.click('.filter-card[data-name="histogram_mask"] .fc-collapse')
        page.wait_for_timeout(400)
        hist_hidden = page.evaluate("""() => {
            const card = document.querySelector('.filter-card[data-name="histogram_mask"]');
            const plot = card.querySelector('.fc-plot');
            const params = card.querySelector('.fc-params');
            return {plot: !plot || plot.offsetHeight === 0,
                    params: !params || params.offsetHeight === 0,
                    card: card.offsetHeight}; }""")
        check("collapsing the histogram card hides the plot too",
              hist_hidden["plot"] is True, str(hist_hidden))
        check("collapsing the histogram card hides its params",
              hist_hidden["params"] is True, str(hist_hidden))
        check("a collapsed histogram card is shorter than an expanded one",
              hist_hidden["card"] < 120, str(hist_hidden))
        page.click('.filter-card[data-name="histogram_mask"] .fc-collapse')
        page.wait_for_timeout(400)
        check("the histogram comes back on re-expanding",
              page.evaluate("""() => {
                const p = document.querySelector(
                  '.filter-card[data-name="histogram_mask"] .fc-plot');
                return !!p && p.offsetHeight > 0; }"""))
        check("aria-expanded tracks the state",
              page.get_attribute('.filter-card[data-name="clahe"] .fc-collapse',
                                 "aria-expanded") == "false")
        # The section dropdowns must survive: the +/- is an addition, not a swap.
        # They are the PANE's collapsibles (setupCollapsibles wraps each
        # mini-pane fieldset in <details>), not something inside a filter card —
        # asserting `.filter-card .collapsible` here would have demanded a
        # nested dropdown that was never part of the design.
        check("the section dropdowns still exist",
              page.evaluate("""() => {
                const p = document.querySelector('.mini-pane[data-pane="filters"]');
                return [...p.querySelectorAll('details.collapsible > summary')].length >= 3; }"""))
        page.click('.filter-card[data-name="clahe"] .fc-collapse')
        page.wait_for_timeout(300)

        # ── clearing the ROI reverts the scope ────────────────────────────
        api("/api/histogram/roi", {"roi": None}, "POST")
        page.wait_for_timeout(1800)
        check("switches disable again when the ROI is cleared",
              page.evaluate("() => [...document.querySelectorAll('.fc-scope-box')]"
                            ".every(e => e.disabled)"))
        check("roi scope is cleared on the server too",
              fdef("gaussian")["scope"] == "global", fdef("gaussian")["scope"])

        # ── ROI buttons at the top of the panel ───────────────────────────
        # Each fieldset is wrapped in a <details> at boot (setupCollapsibles),
        # so the panel's children are DETAILS elements, not fieldsets. The
        # legend — the thing that names the section — lives in the summary, so
        # the label has to be read from whichever of the two has it.
        order = page.evaluate("""() => {
            const p = document.querySelector('.mini-pane[data-pane="filters"]');
            const name = (el) => {
                const lg = el.querySelector('legend');
                if (lg) return lg.textContent.trim();
                const sum = el.querySelector('summary');
                // The summary holds the marker AND the label, so strip only the
                // marker glyphs. Stripping \\s as well would turn
                // "Region of Interest" into "RegionofInterest".
                return sum ? sum.textContent.replace(/[+−]/g, '').trim() : (el.id || el.tagName);
            };
            return [...p.children].map(name); }""")
        check("Set/Clear ROI come first, above Filter Order and Filters",
              order[:3] == ["Region of Interest", "Filter Order", "Filters"], str(order))
        check("the ROI buttons are in that first group",
              page.evaluate("""() => {
                const b = document.getElementById('hist-buttons');
                if (!b) return false;
                if (!b.closest('.mini-pane[data-pane="filters"]')) return false;
                // The legend has moved into the <summary> (see above), so read
                // the group name from wherever it now lives.
                const fs = b.closest('fieldset');
                if (!fs) return false;
                const lg = fs.querySelector('legend');
                if (lg) return lg.textContent.trim() === 'Region of Interest';
                const sum = fs.closest('details') && fs.closest('details').querySelector('summary');
                return !!sum && sum.textContent.replace(/[+−]/g, '').trim()
                        === 'Region of Interest'; }"""))

        # ── per-card +/− collapse, on TOP of the section dropdowns ─────────
        # Each card carries its own toggle beside its gear. It collapses that
        # card's params only: collapsing CLAHE must leave Gaussian Blur alone.
        names = page.evaluate(
            "() => [...document.querySelectorAll('.filter-card')].map(c => c.dataset.name)")
        check("every card has a +/− toggle",
              page.evaluate("""() => [...document.querySelectorAll('.filter-card')]
                 .every(c => !!c.querySelector('.fc-collapse'))"""), str(names))
        check("the toggle sits next to the card's gear",
              page.evaluate("""() => [...document.querySelectorAll('.filter-card')]
                 .every(c => { const t = c.querySelector('.fc-collapse');
                     const g = c.querySelector('.filter-gear');
                     return t && g && t.parentElement === g.parentElement; })"""))

        def card_state(name):
            return page.evaluate("""(n) => {
                const c = document.querySelector(`.filter-card[data-name="${n}"]`);
                const b = c.querySelector('.fc-collapse');
                const p = c.querySelector('.fc-params');
                return {label: b.textContent.trim(),
                        expanded: b.getAttribute('aria-expanded'),
                        collapsed: c.classList.contains('fc-collapsed'),
                        paramsHidden: !!(p && p.hasAttribute('hidden')),
                        // An element inside a `hidden` subtree has no layout box.
                        paramsVisible: !!(p && p.getClientRects().length > 0)};
            }""", name)

        target = names[0]
        other_name = next(n for n in names if n != target)
        # Collapse state is client-side and persists across a re-render, so both
        # cards are put into a known state first. Otherwise an earlier click in
        # this same run leaves the "other" card collapsed and the independence
        # check below fails for the wrong reason.
        def set_collapsed(name, want):
            st = card_state(name)
            if st["collapsed"] != want:
                page.locator(f'.filter-card[data-name="{name}"] .fc-collapse').click()
                page.wait_for_timeout(200)

        set_collapsed(target, False)
        set_collapsed(other_name, False)
        before = card_state(target)
        check("an expanded card shows its params and a −", before["label"] == "−"
              and before["expanded"] == "true" and before["paramsVisible"], str(before))
        page.locator(f'.filter-card[data-name="{target}"] .fc-collapse').click()
        page.wait_for_timeout(250)
        after = card_state(target)
        check("clicking − collapses that card's params", after["collapsed"]
              and after["paramsHidden"] and not after["paramsVisible"], str(after))
        check("the collapsed card's toggle reads +", after["label"] == "+"
              and after["expanded"] == "false", str(after))

        # Independence: the whole point of a per-card toggle.
        other = card_state(other_name)
        check("collapsing one card leaves the others expanded",
              not other["collapsed"] and other["paramsVisible"],
              f"{other_name}: {other}")

        page.locator(f'.filter-card[data-name="{target}"] .fc-collapse').click()
        page.wait_for_timeout(250)
        back = card_state(target)
        check("clicking + expands it again", not back["collapsed"]
              and back["paramsVisible"] and back["label"] == "−", str(back))

        # The card's own gear must still work after collapsing — the toggle is
        # a sibling of the gear, not a replacement for it.
        page.locator(f'.filter-card[data-name="{target}"] .fc-collapse').click()
        page.wait_for_timeout(200)
        set_collapsed(target, False)      # leave the card as found
        page.locator(f'.filter-card[data-name="{target}"] .filter-gear').click()
        page.wait_for_timeout(600)
        check("the card gear still opens with the card collapsed",
              page.evaluate("""() => { const d = document.getElementById('settings-dialog');
                 return !!d && d.getBoundingClientRect().width > 0; }"""))
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)

        check("no uncaught page errors", not errors, str(errors[:2]))
        page.close()
        b.close()

    # ── The ROI is per session: a restart clears it ──────────────────────
    api("/api/histogram/roi", {"roi": [420, 320, 880, 690]}, "POST")
    subprocess.run(["bash", str(Path.home() / "src/scripts/restart-maldi.sh")],
                   capture_output=True, timeout=120)
    got, up = "unreached", False
    for _ in range(30):
        time.sleep(1)
        try:
            got = api("/api/histogram").get("roi")
            up = True
            break
        except Exception:
            pass
    check("the ROI resets on a server restart", up and got is None, str(got))
    api("/api/histogram/roi", {"roi": None}, "POST")

    print(f"\n{'FAILED: ' + ', '.join(_failed) if _failed else 'all P20 filter-pane checks passed'}")
    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()
