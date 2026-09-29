#!/usr/bin/env python3
"""P17 check: the camera keeps its aspect ratio at every legal splitter width.

The bug: #stream-container has `max-height: calc(100vh - --app-chrome)`, which
caps the HEIGHT only. Dragging the splitter past the width the height budget can
honour kept widening the camera while the height stayed pinned, and #stream is
`object-fit: fill`, so the image stretched. Measured before the fix on a
2000x1000 window: 1600x875, an aspect ratio of 1.829 against a native 1.592.

This drives the REAL drag path with the mouse (not by assigning --cam-col, which
bypasses the clamp and so tests CSS rather than behaviour) at three viewport
sizes, and asserts the rendered aspect ratio against the frame's own.

Writes --cam-col and re-checks without a drag would pass on the broken code,
because the clamp is only applied in the drag/keyboard handlers.
"""
import sys

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
# Native is read per-viewport from --stream-ar, so this is a tolerance on the
# rendered ratio. Measured error with the fix: 0.00%. Without it: up to 12.4%.
TOLERANCE = 0.005          # 0.5%
_failed: list[str] = []


def check(name, cond, info=""):
    if cond:
        print(f"ok: {name}")
    else:
        print(f"FAIL: {name} {info}")
        _failed.append(name)


def cam(pg):
    return pg.evaluate("""() => {
        const c = document.getElementById('stream-container').getBoundingClientRect();
        return {w: Math.round(c.width), h: Math.round(c.height), ar: c.width / c.height};
    }""")


def native_ar(pg):
    return pg.evaluate(
        "() => +getComputedStyle(document.documentElement).getPropertyValue('--stream-ar')")


def main():
    with sync_playwright() as pw:
        b = pw.chromium.launch(args=["--no-sandbox"])
        for vw, vh in ((2000, 1000), (1600, 900), (1400, 700)):
            page = b.new_page(viewport={"width": vw, "height": vh})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(BASE + "/", wait_until="networkidle")
            page.wait_for_timeout(3000)
            nat = native_ar(page)
            sp = page.locator("#cam-splitter")
            lay = page.locator("#control-layout").bounding_box()
            print(f"-- {vw}x{vh}, native AR {nat:.4f}")

            worst = 0.0
            worst_at = ""
            for dx in (-800, -300, 0, 300, 800, 1500, 3000):
                bb = sp.bounding_box()
                page.mouse.move(bb["x"] + bb["width"] / 2, bb["y"] + 200)
                page.mouse.down()
                page.mouse.move(lay["x"] + dx, bb["y"] + 200, steps=8)
                page.mouse.up()
                page.wait_for_timeout(220)
                c = cam(page)
                err = abs(c["ar"] - nat) / nat
                if err > worst:
                    worst, worst_at = err, f"{c['w']}x{c['h']}"
            print(f"   worst drag error {worst * 100:.2f}% at {worst_at}")
            check(f"{vw}x{vh}: aspect ratio holds across the drag", worst < TOLERANCE,
                  f"{worst * 100:.2f}% at {worst_at}")

            # End = the legal maximum, which is where the old code broke hardest.
            sp.focus()
            page.keyboard.press("End")
            page.wait_for_timeout(300)
            c = cam(page)
            err = abs(c["ar"] - nat) / nat
            print(f"   max width {c['w']}x{c['h']} -> {err * 100:.2f}%")
            check(f"{vw}x{vh}: aspect ratio holds at maximum width", err < TOLERANCE,
                  f"{c['w']}x{c['h']} err {err * 100:.2f}%")

            # The camera must not have been pushed off the bottom of the window.
            bottom = page.evaluate(
                "() => Math.round(document.getElementById('stream-container')"
                ".getBoundingClientRect().bottom)")
            check(f"{vw}x{vh}: camera fits vertically", bottom <= vh + 1, f"bottom {bottom}")

            # And the right column must survive, or the tabs are unreachable.
            right = page.evaluate(
                "() => Math.round(document.getElementById('right-column')"
                ".getBoundingClientRect().width)")
            check(f"{vw}x{vh}: the tab column is still usable", right >= 200, f"{right}px")

            check(f"{vw}x{vh}: no uncaught page errors", not errors, str(errors[:2]))
            page.close()
        b.close()

    print(f"\n{'FAILED: ' + ', '.join(_failed) if _failed else 'all P17 aspect-ratio checks passed'}")
    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()
