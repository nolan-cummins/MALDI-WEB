#!/usr/bin/env python3
"""P5 browser validation: video transport UI in a real browser.

The MCP browser tool cannot perform a genuine press -> wait -> release gesture
and cannot read <use href> back out of a computed style, so the transport icon
state machine is driven here with Playwright (system Python3).

Checks the SVG sprite, transport controls, disabled state with no source,
load/pause/resume icon transitions, frame retention while paused, restart
rewind, return-to-camera, and that no uncaught page errors occur.

Exits non-zero on the first failed assertion.
"""
import json
import re
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
_clip = "recordings/test.mkv"

_checks = 0
_errors = []
PAGE_ERRORS = []


def check(name, cond, info=""):
    global _checks
    _checks += 1
    if not cond:
        print(f"FAIL: {name} {info}")
        _errors.append(name)
    else:
        print(f"ok: {name} {info}".rstrip())


def api_get(path):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        return json.loads(r.read().decode())


def api_post(path):
    req = urllib.request.Request(BASE + path, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode() or "{}")


def stream_parts(seconds=3.0):
    """Count multipart parts and distinct payload sizes over a window."""
    req = urllib.request.Request(BASE + "/stream.mjpeg",
                                 headers={"Accept": "multipart/x-mixed-replace"})
    parts, sizes = 0, set()
    deadline = time.time() + seconds
    with urllib.request.urlopen(req, timeout=seconds + 5) as r:
        buf = b""
        while time.time() < deadline:
            chunk = r.read(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                m = re.search(rb"--frame\r\nContent-Type: image/jpeg\r\n\r\n", buf)
                if not m:
                    break
                end = buf.find(b"\r\n", m.end())
                if end < 0:
                    break
                parts += 1
                sizes.add(len(buf[m.end():end]))
                buf = buf[end + 2:]
    return parts, len(sizes)


def main():
    api_post(f"/api/camera/start?filepath={_clip}")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        page = browser.new_page()
        page.on("pageerror", lambda e: PAGE_ERRORS.append(str(e)))
        page.goto(BASE + "/", wait_until="domcontentloaded")
        page.wait_for_selector("#transport", timeout=15000)
        page.wait_for_timeout(1500)

        # sprite symbols exist
        for sym in ("icon-play", "icon-pause", "icon-restart", "icon-camera"):
            check(f"sprite {sym}", page.locator(f"symbol#{sym}").count() == 1)

        # transport controls present
        for sel in ("#video-select", "#btn-load-video", "#btn-video-toggle",
                    "#btn-video-restart", "#btn-camera-live", "#transport-status"):
            check(f"control {sel}", page.locator(sel).count() == 1)

        # icon renders with real geometry (not a collapsed 0x0 sprite)
        box = page.locator("#btn-video-toggle .icon").bounding_box()
        check("toggle icon has size", bool(box) and box["width"] > 4 and box["height"] > 4, str(box))

        page.locator('button.mini-tab[data-pane="camera"]').click()
        page.wait_for_timeout(1200)

        def use_href():
            return page.locator("#btn-video-toggle use").get_attribute("href")

        # enabled with a video source; playing state shows the pause icon
        check("toggle enabled for video", page.locator("#btn-video-toggle").is_enabled())
        check("playing shows pause icon", use_href() == "#icon-pause", str(use_href()))
        status = page.locator("#transport-status").inner_text()
        check("status names clip", "test.mkv" in status, status)

        # pause -> play icon
        page.locator("#btn-video-toggle").click()
        page.wait_for_timeout(1200)
        check("paused shows play icon", use_href() == "#icon-play", str(use_href()))
        check("aria-label flips to Resume",
              page.locator("#btn-video-toggle").get_attribute("aria-label") == "Resume")
        status = page.locator("#transport-status").inner_text()
        check("status says paused", "Paused" in status, status)
        check("backend agrees paused", api_get("/api/state")["source"]["video_paused"] is True)

        # frames keep flowing while paused (retained frame, not placeholder)
        parts, distinct = stream_parts(3.0)
        check("stream alive while paused", parts >= 3, f"parts={parts} distinct={distinct}")
        frame_paused = api_get("/api/state")["source"]["frame"]
        page.wait_for_timeout(1500)
        check("frame counter frozen while paused",
              api_get("/api/state")["source"]["frame"] == frame_paused, str(frame_paused))

        # resume -> pause icon, frames advance
        page.locator("#btn-video-toggle").click()
        page.wait_for_timeout(1500)
        check("resumed shows pause icon", use_href() == "#icon-pause", str(use_href()))
        parts, _ = stream_parts(2.0)
        check("stream alive after resume", parts >= 2, f"parts={parts}")
        page.wait_for_timeout(1500)
        check("frame counter advances", api_get("/api/state")["source"]["frame"] > frame_paused)

        # restart rewinds
        before = api_get("/api/state")["source"]["frame"]
        page.locator("#btn-video-restart").click()
        page.wait_for_timeout(1200)
        after = api_get("/api/state")["source"]["frame"]
        check("restart rewinds", after < before or after < 60, f"{before} -> {after}")

        # return to camera disables the video-only controls
        page.locator("#btn-camera-live").click()
        page.wait_for_timeout(2500)
        check("live disables toggle", page.locator("#btn-video-toggle").is_disabled())
        check("live disables restart", page.locator("#btn-video-restart").is_disabled())
        status = page.locator("#transport-status").inner_text()
        check("live status reported", "Live" in status or "No source" in status, status)
        src = api_get("/api/state")["source"]
        check("backend left video mode", src["type"] in ("live", "unavailable"), src["type"])

        check("no page errors", not PAGE_ERRORS, "; ".join(PAGE_ERRORS[:3]))
        page.screenshot(path="/tmp/p5_transport.png", full_page=False)
        browser.close()

    print(f"\n{_checks - len(_errors)}/{_checks} P5 browser checks passed")
    if _errors:
        print("failed: " + ", ".join(_errors))
        sys.exit(1)


if __name__ == "__main__":
    main()
