#!/usr/bin/env python3
"""P24b: the vortex warp's FUNCTIONAL contract (not its pixels).

The warp itself is judged by eye -- a headless screenshot cannot tell a good
tumble from a bad one, and asserting on an interpolated matrix would only
freeze today's easing into the test suite. What must hold mechanically is
everything around it, and two of those are regressions this effect actually
caused:

  * NO dimming backdrop and NO backdrop-filter anywhere. The reference page
    dimmed the viewport; here it blurred the live camera feed.
  * The app must stay clickable while the console is open. The stage used to be
    a full-screen `pointer-events: auto` layer, so every click aimed at the app
    was swallowed (and spent closing the console instead).

Everything else is the ordinary open/close contract, so this doubles as a smoke
test after any change to the mini console.

Usage: python3 tools/phase24b_miniconsole_warp_check.py [base_url]
"""
import sys

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
WARP_MS = 300          # == `transform 300ms` in style.css
SETTLE_MS = WARP_MS + 300
_failed: list[str] = []


def check(name, cond, info=""):
    if cond:
        print(f"ok: {name}")
    else:
        print(f"FAIL: {name} {info}")
        _failed.append(name)


def styles_now(page):
    return page.evaluate("""() => {
      const el = document.getElementById('mini-console');
      const stage = document.getElementById('mini-console-stage');
      const cs = getComputedStyle(stage);
      return {
        stagePointer: cs.pointerEvents,
        stageBackdrop: cs.backdropFilter,
        stageBg: cs.backgroundColor,
        panelBackdrop: getComputedStyle(el).backdropFilter,
        dim: document.getElementById('mini-console-void') ? 'still present' : 'removed',
        active: stage.classList.contains('active'),
      };
    }""")


def origin_now(page):
    # The rotation axis is a constant (the panel's own bottom-right corner), so
    # what has to stay stable is the TRAVEL VECTOR app.js computes from it. It
    # used to be a transform-origin aimed at the button, which drifted because a
    # mid-warp rect was fed back in; the vector is derived from layout offsets
    # and must land on the same value every cycle.
    return page.evaluate(
        "() => { const s = getComputedStyle(document.getElementById('mini-console'));"
        " return s.getPropertyValue('--delta-x').trim() + '/'"
        "      + s.getPropertyValue('--delta-y').trim(); }")


def main():
    with sync_playwright() as pw:
        b = pw.chromium.launch(args=["--no-sandbox"])
        page = b.new_page(viewport={"width": 1600, "height": 950})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE + "/", wait_until="networkidle")
        page.wait_for_timeout(3000)
        # A previous run's saved open state would make the "starts closed"
        # assertion pass for the wrong reason.
        page.evaluate("() => localStorage.removeItem('maldi.miniConsole')")
        page.reload(wait_until="networkidle")
        page.wait_for_timeout(3000)

        print("-- trigger")
        check("a show button is offered", page.is_visible("#mini-console-show"))
        check("the panel starts closed", not page.is_visible("#mini-console"))

        print("-- open")
        page.click("#mini-console-show")
        page.wait_for_timeout(SETTLE_MS)
        check("pressing it opens the panel", page.is_visible("#mini-console"))
        check("the show button hides while open", not page.is_visible("#mini-console-show"))
        # Not `classList.contains('active')`: the P25 rewrite drives the stage
        # with the `hidden` attribute (the class is never toggled, so the old
        # assertion here could only ever fail).
        check("the stage is unhidden while the panel is open",
              page.evaluate("() => !document.getElementById('mini-console-stage').hidden"))

        print("-- the background is left alone")
        st = styles_now(page)
        check("the dimming backdrop element is gone", st["dim"] == "removed", str(st))
        check("nothing blurs the stage", st["stageBackdrop"] in ("none", ""), str(st))
        check("nothing blurs the panel", st["panelBackdrop"] in ("none", ""), str(st))
        check("the stage is click-through", st["stagePointer"] == "none", str(st))
        check("the stage paints nothing over the app",
              st["stageBg"] in ("rgba(0, 0, 0, 0)", "transparent"), str(st))

        # `page.click(sel)` and `element.click()` both dispatch straight to the
        # handler and never run hit-testing, so they pass on a panel that is
        # `pointer-events: none` -- visible, and completely unclickable by a
        # human. elementFromPoint IS the real hit test, so the panel's own
        # controls are asserted through it. This is the check that catches the
        # stage's `pointer-events: none` being inherited by the panel.
        print("-- the panel is actually hit-testable (not just present)")
        hit = page.evaluate(
            """() => {
                const out = {};
                for (const id of ['mini-console-close', 'mini-console-input']) {
                    const el = document.getElementById(id);
                    const r = el.getBoundingClientRect();
                    const top = document.elementFromPoint(r.left + r.width / 2,
                                                          r.top + r.height / 2);
                    out[id] = !!top && (top === el || el.contains(top));
                }
                return out;
            }""")
        check("the close button is the top element at its own centre", hit.get("mini-console-close"))
        check("the command input is the top element at its own centre", hit.get("mini-console-input"))

        print("-- the app stays usable while it is open")
        check("a point over the app resolves to the app, not the stage",
              page.evaluate(
                  "() => document.elementFromPoint(400, 300).closest('#mini-console-stage')") is None)
        page.click('.tab[data-tab="scripts"]', timeout=2000)
        page.wait_for_timeout(500)
        check("tabs are still clickable",
              page.evaluate("() => document.querySelector('.tab.active')?.dataset.tab") == "scripts")
        check("the panel is still open after using the app", page.is_visible("#mini-console"))
        page.click('.tab[data-tab="control"]')
        page.wait_for_timeout(400)

        print("-- the panel is still interactive")
        page.fill("#mini-console-input", "wait ms=20")
        page.press("#mini-console-input", "Enter")
        page.wait_for_timeout(1500)
        check("a command runs from the open panel",
              "Ran" in page.inner_text("#mini-console-status"),
              page.inner_text("#mini-console-status"))
        page.click("#mini-console-collapse")
        page.wait_for_timeout(400)
        check("collapse works while open", not page.is_visible("#mini-console-body"))
        page.click("#mini-console-collapse")
        page.wait_for_timeout(400)
        check("expand works while open", page.is_visible("#mini-console-body"))

        print("-- close")
        page.click("#mini-console-close")
        page.wait_for_timeout(SETTLE_MS)
        check("X closes the panel", not page.is_visible("#mini-console"))
        check("closing brings the show button back", page.is_visible("#mini-console-show"))
        check("the stage is no longer active", not styles_now(page)["active"])

        print("-- escape and a second cycle")
        page.click("#mini-console-show")
        page.wait_for_timeout(SETTLE_MS)
        check("reopens", page.is_visible("#mini-console"))
        o1 = origin_now(page)
        page.keyboard.press("Escape")
        page.wait_for_timeout(SETTLE_MS)
        check("Escape closes it", not page.is_visible("#mini-console"))
        check("show button returns after Escape", page.is_visible("#mini-console-show"))
        page.click("#mini-console-show")
        page.wait_for_timeout(SETTLE_MS)
        check("reopens again", page.is_visible("#mini-console"))
        # The origin is derived from the panel's layout box, not its transformed
        # rect, so it must land in the same place on every cycle. Drifting was
        # the symptom of feeding a mid-warp rect back in as the next origin.
        check("the warp origin is stable across cycles", o1 == origin_now(page),
              f"{o1} != {origin_now(page)}")
        page.keyboard.press("Escape")
        page.wait_for_timeout(SETTLE_MS)

        print("-- persistence")
        page.click("#mini-console-show")
        page.wait_for_timeout(SETTLE_MS)
        page.reload(wait_until="networkidle")
        page.wait_for_timeout(3000)
        check("still open after a reload", page.is_visible("#mini-console"))

        check("no uncaught page errors", not errors, str(errors[:3]))
        b.close()

    print(f"\n{'FAILED: ' + ', '.join(_failed) if _failed else 'all P24b mini-console warp checks passed'}")
    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()

