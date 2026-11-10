#!/usr/bin/env python3
"""On-Demand Deposition (manual): the real pane against a running server.

Source is drops.avi (no pumps). Checks that every dropdown starts closed and is
remembered for the browser session, that a button runs its script and turns into
Stop, that the tip badge follows the tracker and the invert toggle, that the
loop highlights its stage and can be stopped, that a stuck tip stops the loop
with an error, and that Save / Load round-trip every setting.

Run: python tools/oneoffs_deposition_browser_check.py [base_url]
"""
import json
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        fails.append(name)


def api(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, method=method, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode() or "{}")


GATE = {"point_a": [100, 100], "point_b": [200, 100], "name": "g", "threshold": 128}
TIP = {"name": "zz_tip", "type": "gate", "enabled": True, "gates": [GATE], "actions": []}
ARR = {"name": "zz_arr", "type": "array", "enabled": True, "actions": [],
       "start_gate": {**GATE, "name": "s", "point_a": [100, 150], "point_b": [100, 250]},
       "end_gate": {**GATE, "name": "e", "point_a": [300, 150], "point_b": [300, 250]},
       "threshold": 128, "inverted": False}
SCRIPTS = {"zz_long": [{"wait": 1500}], "zz_quick": [{"wait": 1}]}

original_trackers = api("GET", "/api/trackers")["trackers"]
with tempfile.TemporaryDirectory() as tmp, sync_playwright() as p:
    try:
        api("POST", "/api/camera/start?filepath=recordings/drops.avi")
        for name, cmds in SCRIPTS.items():
            api("PUT", f"/api/scripts/{name}", {"commands": cmds})
        api("PUT", "/api/trackers", {"trackers": original_trackers + [TIP, ARR]})

        browser = p.chromium.launch(executable_path="/opt/pw-browsers/chromium")
        ctx = browser.new_context(viewport={"width": 1700, "height": 1100})
        pg = ctx.new_page()
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(BASE)
        time.sleep(2)

        # ── dropdowns start closed and are remembered for the session ──
        n_open = pg.evaluate("document.querySelectorAll('details.collapsible[open]').length")
        n_all = pg.evaluate("document.querySelectorAll('details.collapsible').length")
        check("every section starts closed", n_all > 5 and n_open == 0, (n_open, n_all))
        pg.click('button.mini-tab[data-pane="oneoffs"]')
        depo_details = "details.collapsible:has(#depo-box)"
        check("deposition section closed", pg.evaluate(f"!document.querySelector('{depo_details}').open"))
        pg.click(f"{depo_details} > summary")
        check("opens on click", pg.evaluate(f"document.querySelector('{depo_details}').open"))
        pg.click('button.mini-tab[data-pane="camera"]')
        pg.click('button.mini-tab[data-pane="oneoffs"]')
        check("stays open across a tab switch", pg.evaluate(f"document.querySelector('{depo_details}').open"))
        pg.reload()
        time.sleep(1.5)
        pg.click('button.mini-tab[data-pane="oneoffs"]')
        check("stays open across a reload", pg.evaluate(f"document.querySelector('{depo_details}').open"))
        check("others stay closed", pg.evaluate(
            "document.querySelectorAll('details.collapsible[open]').length") == 1)
        fresh = ctx.browser.new_context().new_page()
        fresh.goto(BASE)
        time.sleep(1.5)
        check("a new browser session starts closed again", fresh.evaluate(
            "document.querySelectorAll('details.collapsible[open]').length") == 0)
        fresh.context.close()

        # ── scripts, trackers, buttons ──
        pg.wait_for_function("document.querySelector('.depo-slot select').options.length > 1")
        for slot in ("push_water", "push_oil", "generate", "move_water", "move_oil"):
            pg.select_option(f'.depo-slot[data-slot="{slot}"] select', "zz_long" if slot == "push_water" else "zz_quick")
        pg.select_option("#depo-tip", "zz_tip")
        pg.select_option("#depo-droplet", "zz_arr")
        btn = '.depo-slot[data-slot="push_water"] button'
        pg.click(btn)
        pg.wait_for_function(f"document.querySelector('{btn}').textContent === 'Stop'", timeout=3000)
        check("button becomes Stop and is greyed", pg.evaluate(
            f"document.querySelector('{btn}').classList.contains('depo-active')"))
        other = '.depo-slot[data-slot="generate"] button'
        check("other buttons are disabled while one runs", pg.evaluate(f"document.querySelector('{other}').disabled"))
        pg.click(btn)
        pg.wait_for_function(f"document.querySelector('{btn}').textContent === 'Push water'", timeout=4000)
        check("pressing Stop ends the script", not api("GET", "/api/oneoffs/deposition/status")["script_running"])
        check("buttons enabled again", pg.evaluate(f"!document.querySelector('{other}').disabled"))
        pg.click(other)
        pg.wait_for_function(f"document.querySelector('{other}').textContent === 'Generate droplet'", timeout=4000)
        check("a short script returns the button to normal by itself", True)

        # ── tip badge and invert ──
        pg.wait_for_function("/WATER|OIL/.test(document.getElementById('depo-tip-badge').textContent)", timeout=8000)
        first = pg.text_content("#depo-tip-badge").strip()
        pg.check("#depo-invert")
        time.sleep(0.6)
        second = pg.text_content("#depo-tip-badge").strip()
        check("invert swaps WATER and OIL", {first, second} == {"WATER", "OIL"}, (first, second))
        pg.uncheck("#depo-invert")

        # ── the loop: highlights a stage, stops on demand ──
        pg.fill("#depo-debounce", "0")
        pg.fill("#depo-settle-gen", "200")
        pg.fill("#depo-settle-push", "200")
        pg.fill("#depo-max-pushes", "100")
        pg.fill("#depo-timeout", "300")
        pg.click("#btn-depo-loop")
        pg.wait_for_function("document.querySelector('#depo-flow li.on') !== null", timeout=5000)
        check("loop button reads Stop and is greyed", pg.text_content("#btn-depo-loop").strip() == "Stop loop"
              and pg.evaluate("document.getElementById('btn-depo-loop').classList.contains('depo-active')"))
        check("inputs lock while the loop runs", pg.evaluate("document.getElementById('depo-debounce').disabled"))
        check("one stage is highlighted", pg.evaluate("document.querySelectorAll('#depo-flow li.on').length") == 1)
        check("phase badge shows the tip state", pg.text_content("#depo-phase").strip() in ("WATER", "OIL"))
        pg.click("#btn-depo-loop")
        pg.wait_for_function("document.getElementById('btn-depo-loop').textContent.trim() === 'Start loop'", timeout=5000)
        st = api("GET", "/api/oneoffs/deposition/status")
        check("stopped at any moment, no error", not st["running"] and not st["error"], st)
        check("inputs unlock", pg.evaluate("!document.getElementById('depo-debounce').disabled"))

        # ── a tip that never flips stops the loop with an error ──
        pg.fill("#depo-max-pushes", "2")
        pg.click("#btn-depo-loop")
        pg.wait_for_function("document.getElementById('depo-status').textContent.includes('pushes')", timeout=15000)
        check("stuck tip -> error shown", "2 pushes" in pg.text_content("#depo-status"), pg.text_content("#depo-status"))
        pg.wait_for_function("document.getElementById('btn-depo-loop').textContent.trim() === 'Start loop'", timeout=5000)

        # ── the history table is capped, scrolls, and is centred ──
        pg.evaluate("""() => {
          const body = document.getElementById('depo-history');
          for (let i = 30; i >= 1; i--) {
            const tr = document.createElement('tr');
            for (const t of [i, 'water', 2, '75.7 µm', '0.123 nL']) {
              const td = document.createElement('td'); td.textContent = String(t); tr.appendChild(td);
            }
            body.appendChild(tr);
          }
        }""")
        m = pg.evaluate("""() => {
          const w = document.querySelector('.depo-history-wrap');
          const cells = [...document.querySelectorAll('#depo-history td, .depo-history th')];
          const one = document.querySelector('#depo-history tr');
          const sizeCell = one.children[3];
          w.scrollTop = 40;
          return { client: w.clientHeight, scroll: w.scrollHeight, max: parseFloat(getComputedStyle(w).maxHeight),
                   top: w.scrollTop, centred: cells.every(c => getComputedStyle(c).textAlign === 'center'),
                   sizeH: sizeCell.getBoundingClientRect().height, idH: one.children[0].getBoundingClientRect().height };
        }""")
        check("history is capped at its max height", m["client"] <= m["max"] + 1, m)
        check("history scrolls instead of growing the page", m["scroll"] > m["client"] and m["top"] > 0, m)
        check("every history cell is centred", m["centred"], m)
        check("a size cell stays on one line", abs(m["sizeH"] - m["idH"]) < 1, m)
        pg.evaluate("document.getElementById('depo-history').replaceChildren()")

        # ── an empty slot is a message, not a blocked Start ──
        pg.select_option('.depo-slot[data-slot="generate"] select', "")
        check("Start is not disabled by an empty slot", pg.evaluate("!document.getElementById('btn-depo-loop').disabled"))
        pg.click("#btn-depo-loop")
        pg.wait_for_function("document.getElementById('depo-status').textContent.includes('generate')", timeout=8000)
        check("empty slot named in the error", "No script chosen" in pg.text_content("#depo-status"))
        pg.select_option('.depo-slot[data-slot="generate"] select', "zz_quick")

        # ── save / load round trip ──
        pg.fill("#depo-debounce", "37")
        pg.fill("#depo-max-pushes", "6")
        pg.check("#depo-invert")
        cfg_path = str(Path(tmp) / "mine")
        pg.once("dialog", lambda d: d.accept(cfg_path))
        pg.click("#btn-depo-save")
        # Playwright's sync API only delivers the dialog event while a call is
        # in flight, so wait with its own timer rather than time.sleep.
        deadline = time.time() + 5
        while time.time() < deadline and not Path(cfg_path + ".json").is_file():
            pg.wait_for_timeout(100)
        saved = json.loads(Path(cfg_path + ".json").read_text()) if Path(cfg_path + ".json").is_file() else {}
        check("config saved as .json with every setting",
              saved.get("kind") == "on_demand_deposition" and saved.get("debounce_ms") == 37
              and saved.get("max_pushes") == 6 and saved.get("invert") is True
              and saved["scripts"]["push_water"] == "zz_long" and saved["trackers"]["tip"] == "zz_tip", saved)
        pg.fill("#depo-debounce", "999")
        pg.uncheck("#depo-invert")
        pg.select_option('.depo-slot[data-slot="push_water"] select', "zz_quick")
        pg.once("dialog", lambda d: d.accept(cfg_path + ".json"))
        pg.click("#btn-depo-load")
        pg.wait_for_function("document.getElementById('depo-debounce').value === '37'", timeout=5000)
        check("load restores every setting", pg.input_value("#depo-max-pushes") == "6"
              and pg.is_checked("#depo-invert")
              and pg.input_value('.depo-slot[data-slot="push_water"] select') == "zz_long"
              and pg.input_value("#depo-tip") == "zz_tip")
        # a script that no longer exists is dropped with a note, not a failure
        api("DELETE", "/api/scripts/zz_long")
        pg.once("dialog", lambda d: d.accept(cfg_path + ".json"))
        pg.click("#btn-depo-load")
        pg.wait_for_function("[...document.querySelectorAll('.toast')].some(t => t.textContent.includes('no longer exists'))", timeout=5000)
        check("a deleted script is left empty on load",
              pg.input_value('.depo-slot[data-slot="push_water"] select') == "")
        check("no page errors", not errs, errs)
        browser.close()
    finally:
        try:
            api("POST", "/api/oneoffs/deposition/stop")
        except Exception:
            pass
        for name in SCRIPTS:
            try:
                api("DELETE", f"/api/scripts/{name}")
            except Exception:
                pass
        api("PUT", "/api/trackers", {"trackers": original_trackers})

print("\nFAILED: " + ", ".join(fails) if fails else "\nall ok")
sys.exit(1 if fails else 0)
