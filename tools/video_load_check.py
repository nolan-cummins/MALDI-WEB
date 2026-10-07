#!/usr/bin/env python3
"""Load recording: the Load button opens a file dialog and plays any video.

The dropdown is gone. The server here has no native dialog (no tkinter), so the
button falls back to a path prompt, which the check answers; what is under test
is that the chosen path is loaded from ANYWHERE (not just recordings/), that a
bad path leaves the current source alone, and that the choice is remembered.

Run: python tools/video_load_check.py [base_url]
"""
import json
import shutil
import sys
import tempfile
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
ROOT = Path(__file__).resolve().parent.parent
fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        fails.append(name)


def api(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, method=method, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def source():
    return api("GET", "/api/state")[1]["source"]


with tempfile.TemporaryDirectory() as tmp, sync_playwright() as p:
    elsewhere = Path(tmp) / "elsewhere" / "my clip.avi"      # outside recordings/, with a space
    elsewhere.parent.mkdir()
    shutil.copy(ROOT / "recordings" / "drops.avi", elsewhere)
    (Path(tmp) / "notes.txt").write_text("not a video")

    api("POST", "/api/camera/start?filepath=recordings/test_clip.avi")
    browser = p.chromium.launch(executable_path="/opt/pw-browsers/chromium")
    pg = browser.new_page(viewport={"width": 1500, "height": 900})
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(BASE)
    pg.wait_for_selector("#btn-load-video")
    pg.wait_for_timeout(1500)
    check("the recording dropdown is gone", pg.locator("#video-select").count() == 0)
    check("Load button is there", pg.locator("#btn-load-video").count() == 1)

    def load(path):
        # Playwright's sync API only delivers the dialog event while a call is
        # in flight, so wait with its own timer.
        pg.once("dialog", lambda d: d.accept(path))
        pg.dispatch_event("#btn-load-video", "click")   # the bar is a hover overlay
        pg.wait_for_timeout(1500)

    before = source()
    check("starts on test_clip.avi", (before["path"] or "").endswith("test_clip.avi"), before)
    load(str(elsewhere))
    after = source()
    check("a video from outside recordings/ loads", (after["path"] or "").endswith("my clip.avi"), after)
    check("it is playing as a video", after["type"] == "video", after)

    load(str(Path(tmp) / "notes.txt"))
    check("a non-video is refused and the current clip keeps playing",
          (source()["path"] or "").endswith("my clip.avi"), source())
    load(str(Path(tmp) / "missing.avi"))
    check("a missing file is refused and the current clip keeps playing",
          (source()["path"] or "").endswith("my clip.avi"), source())
    check("API: not a video -> 400", api("POST", "/api/camera/start?filepath=" + str(Path(tmp) / "notes.txt"))[0] == 400)
    check("API: missing -> 404", api("POST", "/api/camera/start?filepath=" + str(Path(tmp) / "x.avi"))[0] == 404)

    remembered = pg.evaluate("localStorage.getItem('maldi.videoDir')")
    check("the folder of the last load is remembered", remembered == str(elsewhere.parent), remembered)
    check("no page errors", not errs, errs)
    browser.close()
    api("POST", "/api/camera/start?filepath=recordings/drops.avi")

print("\nFAILED: " + ", ".join(fails) if fails else "\nall ok")
sys.exit(1 if fails else 0)
