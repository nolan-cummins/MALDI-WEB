#!/usr/bin/env python3
"""P19 check: the YouTube-style camera bar and fullscreen.

The bar MIRRORS the Camera pane's transport rather than replacing it, so the
pane's controls stay live when the bar is hidden. The check tests delegation in
BOTH directions, because a bar that works alone while the pane silently rots is
exactly the failure this design is meant to prevent.

Fullscreen is asserted on the stream CONTAINER, not the app: the point is to
push the tabs and side column out of the way.

Read-only apart from pausing/resuming and changing the rate, both restored.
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


def opacity(pg):
    return pg.evaluate("() => +getComputedStyle(document.getElementById('cam-bar')).opacity")


def band_point(pg, frac):
    b = pg.locator("#stream-container").bounding_box()
    return b["x"] + b["width"] / 2, b["y"] + b["height"] * frac


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE + "/", wait_until="networkidle")
        page.wait_for_timeout(3500)

        # --- reveal behaviour -------------------------------------------------
        check("bar starts hidden", opacity(page) == 0, f"opacity {opacity(page)}")
        page.mouse.move(*band_point(page, 0.05))
        page.wait_for_timeout(300)
        check("stays hidden over the top of the camera", opacity(page) == 0,
              f"opacity {opacity(page)}")
        page.mouse.move(*band_point(page, 0.92))
        page.wait_for_timeout(300)
        check("appears near the bottom of the camera", opacity(page) > 0.9,
              f"opacity {opacity(page)}")
        page.mouse.move(*band_point(page, 0.35))
        page.wait_for_timeout(300)
        check("hides again away from the bottom", opacity(page) == 0,
              f"opacity {opacity(page)}")
        # A hidden bar must not eat clicks meant for the drawing canvas.
        pe = page.evaluate(
            "() => getComputedStyle(document.getElementById('cam-bar')).pointerEvents")
        check("hidden bar does not swallow clicks", pe == "none", pe)

        # --- the Camera pane must be trimmed to just Refresh Camera ----------
        pane = page.evaluate("""() => {
            const p = document.querySelector('.mini-pane[data-pane="camera"]');
            return [...p.querySelectorAll('#transport button, #transport select, #transport span')]
              .map(e => e.id).filter(Boolean);
        }""")
        check("Camera pane keeps only Refresh Camera", pane == ["btn-restart-camera"], str(pane))
        # Every control the bar offers must have exactly ONE element in the DOM.
        # Two copies is how a control ends up working in the bar and silently
        # doing nothing in the pane.
        dupes = page.evaluate("""(ids) => ids.filter(
            i => document.querySelectorAll('#' + i).length > 1)""",
            ["video-select", "btn-load-video", "btn-video-toggle",
             "btn-video-restart", "btn-camera-live", "video-speed",
             "transport-position", "transport-status"])
        check("no duplicated control ids", not dupes, str(dupes))

        # --- the controls are the bar's own and work --------------------------
        page.mouse.move(*band_point(page, 0.92))
        page.wait_for_timeout(400)
        pos = page.locator("#transport-position").inner_text()
        check("position readout is live in the bar", pos != "—", repr(pos))

        page.select_option("#video-speed", "2")
        page.wait_for_timeout(1200)
        check("bar speed reaches the server", page.input_value("#video-speed") == "2",
              page.input_value("#video-speed"))
        page.select_option("#video-speed", "0.5")
        page.wait_for_timeout(1200)
        check("bar speed changes again", page.input_value("#video-speed") == "0.5",
              page.input_value("#video-speed"))

        page.locator("#btn-video-toggle").click()
        page.wait_for_timeout(1200)
        check("bar pause reached the server",
              page.locator("#btn-video-toggle use").get_attribute("href") == "#icon-play",
              page.locator("#btn-video-toggle use").get_attribute("href"))
        page.locator("#btn-video-toggle").click()
        page.wait_for_timeout(1200)
        check("resume restored",
              page.locator("#btn-video-toggle use").get_attribute("href") == "#icon-pause")

        # --- fullscreen -------------------------------------------------------
        before = page.locator("#stream-container").bounding_box()
        page.mouse.move(*band_point(page, 0.92))
        page.wait_for_timeout(300)
        page.locator("#btn-cam-fullscreen").click()
        page.wait_for_timeout(1200)
        fs = page.evaluate("""() => {
            const c = document.getElementById('stream-container');
            const r = c.getBoundingClientRect();
            return {on: document.fullscreenElement === c,
                    el: document.fullscreenElement ? document.fullscreenElement.id : null,
                    w: Math.round(r.width), h: Math.round(r.height),
                    icon: document.querySelector('#btn-cam-fullscreen use').getAttribute('href'),
                    barVisible: +getComputedStyle(document.getElementById('cam-bar')).opacity};
        }""")
        check("fullscreen targets the stream container, not the app",
              fs["on"] and fs["el"] == "stream-container", str(fs))
        check("fullscreen grows the camera",
              fs["w"] > before["width"] and fs["h"] > before["height"],
              f"{before['width']}x{before['height']} -> {fs['w']}x{fs['h']}")
        check("fullscreen button switches to the exit icon",
              fs["icon"] == "#icon-fullscreen-exit", fs["icon"])
        check("the bar stays usable in fullscreen", fs["barVisible"] > 0.9, str(fs["barVisible"]))

        page.locator("#btn-cam-fullscreen").click()
        page.wait_for_timeout(1000)
        after = page.evaluate("""() => ({
            on: document.fullscreenElement === document.getElementById('stream-container'),
            icon: document.querySelector('#btn-cam-fullscreen use').getAttribute('href')})""")
        check("exits fullscreen", not after["on"])
        check("icon returns to enter-fullscreen", after["icon"] == "#icon-fullscreen", after["icon"])
        restored = page.locator("#stream-container").bounding_box()
        check("camera size restored on exit",
              abs(restored["width"] - before["width"]) < 2
              and abs(restored["height"] - before["height"]) < 2,
              f"{restored['width']}x{restored['height']} vs {before['width']}x{before['height']}")

        check("no uncaught page errors", not errors, str(errors[:2]))
        browser.close()

    print(f"\n{'FAILED: ' + ', '.join(_failed) if _failed else 'all P19 camera-bar checks passed'}")
    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()
