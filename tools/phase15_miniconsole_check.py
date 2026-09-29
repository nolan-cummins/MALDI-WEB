#!/usr/bin/env python3
"""P15 rendered check: floating mini console.

The load-bearing property is that the mini console is a SECOND VIEW of one
stream, not a second stream. Asserting "the panel exists" proves nothing: a
duplicated websocket would look identical in a screenshot while replaying the
buffer twice. So the primary assertions are:

  * both feeds hold the SAME rows (one stream, two renderers)
  * command history is shared in BOTH directions (one history, not two)
  * the title-bar count and the command message are independent elements

That last one is not hypothetical: they originally shared one element, so every
error wiped the count. The negative control for it reverts that exact line.

Also covers drag + persistence, off-screen clamping, collapse, keyboard paths.
"""
import sys

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
_failed: list[str] = []


def check(name, cond, info=""):
    if cond:
        print(f"ok: {name}")
    else:
        print(f"FAIL: {name} {info}")
        _failed.append(name)


def main():
    with sync_playwright() as pw:
        b = pw.chromium.launch(args=["--no-sandbox"])
        page = b.new_page(viewport={"width": 1800, "height": 1000})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE + "/", wait_until="networkidle")
        page.wait_for_timeout(3500)
        # A previous run's saved position would make the drag assertions pass on
        # the first frame for the wrong reason, so start from a known state.
        page.evaluate("() => localStorage.removeItem('maldi.miniConsole')")
        page.reload(wait_until="networkidle")
        page.wait_for_timeout(3000)

        check("panel starts hidden", not page.is_visible("#mini-console"))
        check("a show button is offered", page.is_visible("#mini-console-show"))

        page.click("#mini-console-show")
        page.wait_for_timeout(1200)
        check("panel opens", page.is_visible("#mini-console"))
        check("show button hides while open", not page.is_visible("#mini-console-show"))

        mini_rows = page.locator("#mini-console-feed .log-row").count()
        tab_rows = page.locator("#console-feed .log-row").count()
        check("mini feed has rows", mini_rows > 0, str(mini_rows))
        # The core anti-duplication assertion.
        check("both feeds show the same rows (one stream, two views)",
              mini_rows == tab_rows, f"mini={mini_rows} tab={tab_rows}")

        # Filters are shared, because logPasses is one function.
        page.click('.tab[data-tab="console"]')
        page.wait_for_timeout(600)
        page.check("#console-errors")
        page.wait_for_timeout(600)
        errs_mini = page.locator("#mini-console-feed .log-row.lvl-error").count()
        errs_tab = page.locator("#console-feed .log-row.lvl-error").count()
        check("errors-only filter applies to both feeds", errs_mini == errs_tab,
              f"mini={errs_mini} tab={errs_tab}")
        page.uncheck("#console-errors")
        page.wait_for_timeout(400)

        print("-- title bar count vs command message")
        count_before = page.inner_text("#mini-console-count")
        page.fill("#mini-console-input", "wait duration=50")   # invalid on purpose
        page.press("#mini-console-input", "Enter")
        page.wait_for_timeout(1500)
        msg = page.inner_text("#mini-console-status")
        count_after = page.inner_text("#mini-console-count")
        check("an error is reported", "Unknown parameter" in msg, msg)
        # The regression this whole assertion exists for.
        check("the error does not wipe the line count", count_after != "", repr(count_after))
        check("count is a number, not the message",
              count_after.endswith("lines") or count_after.endswith("line"), count_after)
        check("count is a real tally", count_before.strip() != "", repr(count_before))

        page.fill("#mini-console-input", "wait ms=20")
        page.press("#mini-console-input", "Enter")
        page.wait_for_timeout(1500)
        check("a valid command reports success",
              "Ran" in page.inner_text("#mini-console-status"),
              page.inner_text("#mini-console-status"))
        grew = int(count_after.split()[0]) if count_after.split() else 0
        now_n = int(page.inner_text("#mini-console-count").split()[0])
        check("count advances as lines arrive", now_n > grew, f"{grew} -> {now_n}")

        print("-- shared command history (both directions)")
        page.click("#console-input")
        page.press("#console-input", "ArrowUp")
        page.wait_for_timeout(300)
        check("the tab recalls a command run in the mini console",
              page.input_value("#console-input") == "wait ms=20",
              repr(page.input_value("#console-input")))
        page.fill("#console-input", "wait ms=30")
        page.press("#console-input", "Enter")
        page.wait_for_timeout(1200)
        page.click("#mini-console-input")
        page.press("#mini-console-input", "ArrowUp")
        page.wait_for_timeout(300)
        check("the mini console recalls a command run in the tab",
              page.input_value("#mini-console-input") == "wait ms=30",
              repr(page.input_value("#mini-console-input")))
        print("-- drag, clamp and persistence")
        before = page.locator("#mini-console").bounding_box()
        head = page.locator("#mini-console-head").bounding_box()
        page.mouse.move(head["x"] + 120, head["y"] + 8)
        page.mouse.down()
        page.mouse.move(head["x"] - 500, head["y"] - 260, steps=14)
        page.mouse.up()
        page.wait_for_timeout(700)
        after = page.locator("#mini-console").bounding_box()
        check("the panel moves when dragged",
              abs(after["x"] - before["x"]) > 200 and abs(after["y"] - before["y"]) > 150,
              f"{before['x']:.0f},{before['y']:.0f} -> {after['x']:.0f},{after['y']:.0f}")

        # Dragged far off-screen: must be clamped back into view, or the handle
        # is unreachable and the panel is stuck off-screen for good.
        h2 = page.locator("#mini-console-head").bounding_box()
        page.mouse.move(h2["x"] + 60, h2["y"] + 8)
        page.mouse.down()
        page.mouse.move(-600, -600, steps=12)
        page.mouse.up()
        page.wait_for_timeout(600)
        box = page.locator("#mini-console").bounding_box()
        check("an off-screen drag is clamped back into view",
              box["x"] >= 0 and box["y"] >= 0 and box["x"] < 1800 and box["y"] < 1000,
              f"x={box['x']:.0f} y={box['y']:.0f}")

        page.mouse.move(box["x"] + 100, box["y"] + 8)
        page.mouse.down()
        page.mouse.move(box["x"] - 400, box["y"] + 200, steps=10)
        page.mouse.up()
        page.wait_for_timeout(600)
        pos = page.locator("#mini-console").bounding_box()
        page.reload(wait_until="networkidle")
        page.wait_for_timeout(3000)
        after_reload = page.locator("#mini-console").bounding_box()
        check("panel is still open after a reload", page.is_visible("#mini-console"))
        check("position survives a reload",
              abs(after_reload["x"] - pos["x"]) < 3 and abs(after_reload["y"] - pos["y"]) < 3,
              f"{pos['x']:.0f},{pos['y']:.0f} -> {after_reload['x']:.0f},{after_reload['y']:.0f}")

        print("-- collapse")
        page.click("#mini-console-collapse")
        page.wait_for_timeout(500)
        check("collapse hides the body", not page.is_visible("#mini-console-body"))
        check("the count stays readable when collapsed",
              page.is_visible("#mini-console-count"), page.inner_text("#mini-console-count"))
        chev = page.locator("#mini-console-collapse use").get_attribute("href")
        check("chevron flips to expand", chev == "#icon-chevron-up", str(chev))
        page.click("#mini-console-collapse")
        page.wait_for_timeout(400)
        check("expand restores the body", page.is_visible("#mini-console-body"))

        print("-- floats over other tabs")
        page.click('.tab[data-tab="control"]')
        page.wait_for_timeout(600)
        check("visible on the Control tab", page.is_visible("#mini-console"))
        page.click("#mini-console-close")
        # The close warp is 800ms (WARP_MS in app.js must match the CSS
        # transform duration); the panel stays in the DOM until it finishes, so
        # anything that waits less than that sees a visible panel.
        page.wait_for_timeout(1200)
        check("close hides the panel", not page.is_visible("#mini-console"))
        check("close brings the show button back", page.is_visible("#mini-console-show"))
        page.click("#mini-console-show")
        page.wait_for_timeout(500)
        check("show reopens it", page.is_visible("#mini-console"))

        check("no uncaught page errors", not errors, str(errors[:3]))
        b.close()

    print(f"\n{'FAILED: ' + ', '.join(_failed) if _failed else 'all P15 mini-console checks passed'}")
    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()
