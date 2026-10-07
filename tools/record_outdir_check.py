#!/usr/bin/env python3
"""Recording output folder: the session lands where the operator chose.

Needs a running server with a frame source (the check loads the test clip).
Run: python tools/record_outdir_check.py [base_url]
"""
import json
import shutil
import sys
import tempfile
import urllib.error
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
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def wait_frames():
    import time
    api("POST", "/api/camera/start?filepath=recordings/test_clip.avi")
    for _ in range(40):
        if api("GET", "/api/state")[1].get("frame_w"):
            return True
        time.sleep(0.25)
    return False


def record(body, seconds=0.8):
    import time
    s, r = api("POST", "/api/record/start", {"fps": 30, "encoder_settings": {"encoder": "libx264"}, **body})
    if s != 200:
        return s, r, None
    time.sleep(seconds)
    return s, r, api("POST", "/api/record/stop", {})[1]


check("a frame source is available", wait_frames())
tmp = Path(tempfile.mkdtemp(prefix="rec_outdir_"))
made = []
try:
    # ── API ──
    s, r, stop = record({"output_dir": str(tmp / "a" / "b"), "save_location": "run1"})
    session = Path(r.get("session", "")) if s == 200 else None
    made.append(session)
    check("an absolute folder that does not exist yet is created and used",
          s == 200 and session.parent == (tmp / "a" / "b").resolve(), (s, r))
    check("the session folder is NAME_timestamp inside it", session and session.name.startswith("run1_"))
    check("it holds the deliverables", session and all((session / f).is_file()
          for f in ("raw.mkv", "processed.mkv", "data.csv", "manifest.json")),
          sorted(p.name for p in session.iterdir()) if session and session.exists() else None)
    check("the stop response names the same folder", stop and stop.get("session") == str(session), stop and stop.get("session"))

    s, r, _ = record({"save_location": "default"})
    made.append(Path(r["session"]) if s == 200 else None)
    check("blank output_dir still means recordings/", s == 200 and Path(r["session"]).parent == (ROOT / "recordings").resolve(), (s, r))

    rel = f"recordings/_outdir_rel_{tmp.name}"
    s, r, _ = record({"output_dir": rel, "save_location": "rel"})
    made.append(Path(r["session"]) if s == 200 else None)
    check("a relative folder is taken from the app folder",
          s == 200 and Path(r["session"]).parent == (ROOT / rel).resolve(), (s, r))

    s, r, _ = record({"output_dir": str(tmp), "save_location": "../../etc/evil"})
    made.append(Path(r["session"]) if s == 200 else None)
    check("a name is only ever a folder-name stem, never a path",
          s == 200 and Path(r["session"]).parent == tmp.resolve() and "evil" in Path(r["session"]).name, (s, r))

    afile = tmp / "a_file.txt"
    afile.write_text("x")
    s, r = api("POST", "/api/record/start", {"output_dir": str(afile)})
    check("a path that is a file is refused with a clear message",
          s == 400 and "folder" in json.dumps(r).lower(), (s, r))
    s, r = api("POST", "/api/record/start", {"output_dir": str(afile / "inside")})
    check("a folder that cannot be created is refused (400, not a crash)", s == 400, (s, r))
    s, r = api("POST", "/api/record/start", {"output_dir": "bad\0path"})
    check("a NUL in the path is refused", s == 400, (s, r))
    check("none of the refusals left a recording running", api("GET", "/api/state")[1].get("recording") in (False, None))

    s, r = api("GET", "/api/record/encoder-info")
    check("encoder-info reports the default folder", r.get("default_output_dir") == str(ROOT / "recordings"), r.get("default_output_dir"))
    s, r = api("POST", "/api/pick-dir", {"start": str(tmp)})
    check("pick-dir answers (a path, or 501 with no display)", s in (200, 501), (s, r))
    s, r = api("POST", "/api/oneoffs/pick-dir")
    check("the One-Offs pick-dir route still answers", s in (200, 501), (s, r))

    # ── UI: the folder field and the button ──
    errors = []
    with sync_playwright() as pw:
        br = pw.chromium.launch()
        pg = br.new_page(viewport={"width": 1500, "height": 1000})
        # Sections start closed (they are remembered per session); open them as they appear.
        pg.add_init_script('new MutationObserver(() => document.querySelectorAll("details.collapsible:not([open])").forEach(d => d.open = true)).observe(document, {childList: true, subtree: true})')
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(BASE, wait_until="load", timeout=20000)
        pg.wait_for_timeout(1500)
        pg.click('button.mini-tab[data-pane="recording"]')
        pg.wait_for_timeout(300)
        check("the Recording pane has a Folder field and a browse button",
              pg.is_visible("#rec-dir") and pg.is_visible("#btn-rec-dir"))
        ui_dir = tmp / "from_ui"
        pg.fill("#rec-dir", str(ui_dir))
        pg.fill("#rec-location", "uirun")
        pg.fill("#rec-fps", "30")
        pg.select_option("#rec-enc", "libx264")
        with pg.expect_response(lambda x: "/api/record/start" in x.url, timeout=20000) as ri:
            pg.click("#btn-record")
        body = json.loads(ri.value.request.post_data or "{}")
        check("Record sends the chosen folder", body.get("output_dir") == str(ui_dir), body)
        pg.wait_for_timeout(1000)
        with pg.expect_response(lambda x: "/api/record/stop" in x.url, timeout=60000) as ri:
            pg.click("#btn-stop-record")
        stop = json.loads(ri.value.text())
        made.append(Path(stop["session"]) if stop.get("session") else None)
        check("the UI recording is in that folder", stop.get("session", "").startswith(str(ui_dir.resolve())), stop.get("session"))
        # remembered across a reload
        pg.reload(wait_until="load")
        pg.wait_for_timeout(800)
        pg.click('button.mini-tab[data-pane="recording"]')
        check("the folder is remembered after a reload", pg.input_value("#rec-dir") == str(ui_dir), pg.input_value("#rec-dir"))
        pg.fill("#rec-dir", "")
        pg.dispatch_event("#rec-dir", "input")
        with pg.expect_response(lambda x: "/api/record/start" in x.url, timeout=20000) as ri:
            pg.click("#btn-record")
        body = json.loads(ri.value.request.post_data or "{}")
        check("an empty field sends no folder (server default)", "output_dir" not in body, body)
        pg.wait_for_timeout(800)
        with pg.expect_response(lambda x: "/api/record/stop" in x.url, timeout=60000) as ri:
            pg.click("#btn-stop-record")
        stop = json.loads(ri.value.text())
        made.append(Path(stop["session"]) if stop.get("session") else None)
        # the browse button must fail soft where there is no display for a dialog
        pg.fill("#rec-dir", str(tmp))
        with pg.expect_response(lambda x: "/api/pick-dir" in x.url, timeout=30000) as ri:
            pg.click("#btn-rec-dir")
        check("browse button reaches the server dialog route", ri.value.status in (200, 501), ri.value.status)
        pg.wait_for_timeout(300)
        check("a failed dialog keeps what was typed", pg.input_value("#rec-dir") == str(tmp) or ri.value.status == 200,
              pg.input_value("#rec-dir"))
        check("no page errors", not errors, errors[:3])
        br.close()
finally:
    for m in made:
        if m and ROOT in m.resolve().parents:
            shutil.rmtree(m, ignore_errors=True)
    shutil.rmtree(ROOT / "recordings" / f"_outdir_rel_{tmp.name}", ignore_errors=True)
    shutil.rmtree(tmp, ignore_errors=True)

print()
print("FAILED: " + ", ".join(fails) if fails else "all record-output-folder checks passed")
sys.exit(1 if fails else 0)
