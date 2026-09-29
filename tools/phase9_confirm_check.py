#!/usr/bin/env python3
"""Tracker delete: async confirm that does not stall the UI.

Regression: the delete path used native confirm(), which blocks the main
thread. While it was open the MJPEG stream stalled, the tracker plot froze and
the WebSocket handlers stopped — the whole app appeared to hang.

Asserts:
  1. No native confirm()/alert()/prompt() remains in app.js.
  2. The dialog is a real <dialog> with its own styling, not a native popup.
  3. With the dialog OPEN, the main thread is still responsive: an animation
     frame runs, the stream's currentTime advances, and the FPS readout moves.
  4. Cancel / Escape / backdrop click all dismiss and keep the tracker.
  5. Confirm deletes, and only then.

Run: python3 tools/phase9_confirm_check.py [base_url]
"""
import hashlib
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
REPO = Path(__file__).resolve().parent.parent
_checks = 0


def check(name, cond, info=""):
    global _checks
    _checks += 1
    if not cond:
        print(f"FAIL: {name} {info}")
        sys.exit(1)
    print(f"ok: {name}")


def trackers():
    with urllib.request.urlopen(BASE + "/api/trackers", timeout=15) as r:
        return [t["name"] for t in json.loads(r.read())["trackers"]]


def put_trackers(items):
    """Restore server-side tracker state (the file alone is not enough)."""
    req = urllib.request.Request(
        BASE + "/api/trackers", method="PUT",
        headers={"Content-Type": "application/json"},
        data=json.dumps({"trackers": items}).encode())
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as exc:  # restore is best-effort
        print(f"warn: could not restore trackers via API: {exc}")


def main():
    src = (REPO / "static" / "app.js").read_text()
    page_html = (REPO / "static" / "index.html").read_text()
    css = (REPO / "static" / "style.css").read_text()

    # ── 1 & 2: no native modals, a real styled dialog ──────────────────────
    # Strip comments first: prose like "Native confirm() blocks the thread"
    # is not a call, and the docs for askConfirm deliberately name it.
    code = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    code = re.sub(r"(?m)//.*$", "", code)
    calls = re.findall(r"(?<![.\w])(confirm|alert|prompt)\s*\(", code)
    check("no native confirm/alert/prompt calls", not calls, str(calls))
    check("dialog markup exists", 'id="confirm-dialog"' in page_html)
    check("dialog is styled", "#confirm-dialog" in css and "#confirm-dialog::backdrop" in css)
    check("askConfirm helper exists", "function askConfirm" in src)

    backdrop_css = ""
    for m in re.finditer(r"([^{}]*::backdrop[^{]*)\{([^}]*)\}", css):
        if "confirm-dialog" in m.group(1):
            backdrop_css += m.group(2)

    backup = (REPO / "trackers.json").read_text()
    try:
        with sync_playwright() as pw:
            br = pw.chromium.launch(executable_path="/usr/bin/chromium",
                                    args=["--no-sandbox"], headless=True)
            pg = br.new_page(viewport={"width": 1500, "height": 950})
            errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.goto(BASE, wait_until="domcontentloaded")
            pg.wait_for_selector('button.mini-tab[data-pane="trackers"]',
                                 state="attached", timeout=20000)
            pg.click('button.mini-tab[data-pane="trackers"]')
            pg.wait_for_timeout(700)

            before = trackers()
            check("there is a tracker to delete", bool(before), str(before))
            # This codebase renders tracker rows as <li data-name>, same as the
            # scripts list — scope to #trackers-list so the two can't collide.
            pg.click(f'#trackers-list li.pane-item[data-name="{before[0]}"]')
            pg.wait_for_timeout(300)

            # ── 3: the main thread must stay live while the dialog is open ──
            # Compare against a pre-dialog baseline rather than an absolute
            # count: headless chromium frame rate is not meaningful on its own.
            # A native confirm() (the bug) drives this toward 0-1 frames;
            # a costly ::backdrop blur over the live stream halves it.
            raf = """async () => {
              const t0 = performance.now(); let n = 0;
              await new Promise(res => {
                const tick = () => { n++; (performance.now() - t0 < 700) ? requestAnimationFrame(tick) : res(); };
                requestAnimationFrame(tick);
              });
              return n;
            }"""
            baseline = min(pg.evaluate(raf) for _ in range(3))

            pg.click("#btn-tracker-delete")
            pg.wait_for_selector("#confirm-dialog[open]", timeout=5000)

            frames = min(pg.evaluate(raf) for _ in range(3))
            check("main thread still animating with dialog open", frames > 5, f"frames={frames}")
            ratio = frames / max(baseline, 1)
            check("dialog costs <25% of frame budget", ratio > 0.75,
                  f"open={frames} closed={baseline} ratio={ratio:.2f}")
            # Lock the fix in: a blur on the backdrop re-rasterises the live
            # MJPEG stream on every paint and costs ~60% of the frame budget.
            check("backdrop has no costly blur",
                  "backdrop-filter" not in backdrop_css, backdrop_css.strip())

            # MJPEG has no duration, so <img>.currentTime is always undefined.
            # The honest proof that frames keep arriving is that the rendered
            # pixels keep changing: hash a crop of the stream region twice.
            box = pg.query_selector("#stream-container").bounding_box()
            crop = {"x": box["x"] + 20, "y": box["y"] + 20,
                    "width": 160, "height": 90}
            h1 = hashlib.md5(pg.screenshot(clip=crop)).hexdigest()
            # Counting live state-WS messages proves the socket handler is
            # still running. Comparing the rendered FPS *text* is flaky: it is
            # rounded, and two samples can easily read the same value.
            pg.evaluate("""() => {
              window.__wsCount = 0;
              const proto = location.protocol === 'https:' ? 'wss' : 'ws';
              const probe = new WebSocket(`${proto}://${location.host}/ws`);
              probe.onmessage = () => { window.__wsCount++; };
              window.__probe = probe;
            }""")
            pg.wait_for_timeout(1500)
            h2 = hashlib.md5(pg.screenshot(clip=crop)).hexdigest()
            ws_count = pg.evaluate("window.__wsCount")
            pg.evaluate("window.__probe && window.__probe.close()")
            check("stream keeps advancing with dialog open", h1 != h2, f"{h1[:8]} -> {h2[:8]}")
            check("state websocket still delivering", ws_count > 5, f"messages={ws_count}")

            # ── 4a: Escape cancels ─────────────────────────────────────────
            pg.keyboard.press("Escape")
            pg.wait_for_timeout(400)
            check("escape dismissed the dialog", pg.locator("#confirm-dialog[open]").count() == 0)
            check("escape kept the tracker", trackers() == before, str(trackers()))

            # ── 4b: Cancel button ─────────────────────────────────────────
            pg.click("#btn-tracker-delete")
            pg.wait_for_selector("#confirm-dialog[open]", timeout=5000)
            pg.click("#confirm-cancel")
            pg.wait_for_timeout(400)
            check("cancel kept the tracker", trackers() == before, str(trackers()))

            # ── 4c: backdrop click ────────────────────────────────────────
            pg.click("#btn-tracker-delete")
            pg.wait_for_selector("#confirm-dialog[open]", timeout=5000)
            pg.mouse.click(12, 12)          # outside the dialog box
            pg.wait_for_timeout(400)
            check("backdrop click dismissed the dialog",
                  pg.locator("#confirm-dialog[open]").count() == 0)
            check("backdrop click kept the tracker", trackers() == before, str(trackers()))

            # ── 5: confirm actually deletes ───────────────────────────────
            pg.click("#btn-tracker-delete")
            pg.wait_for_selector("#confirm-dialog[open]", timeout=5000)
            pg.click("#confirm-ok")
            pg.wait_for_timeout(900)
            after = trackers()
            check("confirm deleted the tracker", before[0] not in after, f"{before} -> {after}")
            check("dialog closed after confirming",
                  pg.locator("#confirm-dialog[open]").count() == 0)
            check("no page errors", not errs, str(errs))
            br.close()
    finally:
        # Restore what the run started with — and push it through the API as
        # well. Rewriting trackers.json alone leaves the server holding the
        # deleted set in memory, so the next run finds an empty list.
        (REPO / "trackers.json").write_text(backup)
        put_trackers(json.loads(backup))
        print(f"restored trackers.json ({len(json.loads(backup))} tracker(s))")

    print(f"\n{_checks} checks passed")


if __name__ == "__main__":
    main()
