#!/usr/bin/env python3
"""A new tracker's Edge Action is off, with no script selected.

The editor used to show the first script in the list, ticked Enabled, and the
first Save stored that as a live action. Against a running server (drops.avi,
no hardware): a tracker with no action opens as None / unticked, saving it
stores no action, choosing a script does not arm it, and one tracker's script
never carries over to the next.

Run: python tools/tracker_action_default_check.py [base_url]
"""
import json
import sys
import urllib.request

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


def gate(name, actions):
    return {"name": name, "type": "gate", "enabled": True, "actions": actions,
            "gates": [{"point_a": [10, 200], "point_b": [60, 200], "name": "g", "threshold": 128}]}


def mine():
    return {t["name"]: t for t in api("GET", "/api/trackers")["trackers"]}


original = api("GET", "/api/trackers")["trackers"]
try:
    api("POST", "/api/camera/start?filepath=recordings/drops.avi")
    api("PUT", "/api/scripts/zz_aaa", {"commands": [{"wait": 1}]})
    api("PUT", "/api/scripts/zz_bbb", {"commands": [{"wait": 1}]})
    armed = {"target": "script", "command": "zz_bbb", "edge": "falling", "enabled": True}
    api("PUT", "/api/trackers", {"trackers": [gate("zz_new", []), gate("zz_armed", [armed])]})

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path="/opt/pw-browsers/chromium")
        pg = browser.new_page(viewport={"width": 1500, "height": 1000})
        pg.add_init_script('new MutationObserver(() => document.querySelectorAll("details.collapsible:not([open])")'
                           '.forEach(d => d.open = true)).observe(document, {childList: true, subtree: true})')
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(BASE)
        pg.wait_for_timeout(1500)
        pg.click('button.mini-tab[data-pane="trackers"]')

        def open_tracker(name):
            pg.click(f'#trackers-list .pane-item[data-name="{name}"], .pane-item[data-name="{name}"]')
            pg.wait_for_timeout(300)

        def form():
            return pg.evaluate("""() => ({script: document.getElementById('trk-script').value,
                enabled: document.getElementById('trk-act-enabled').checked,
                canEnable: !document.getElementById('trk-act-enabled').disabled,
                options: [...document.getElementById('trk-script').options].map(o => o.value)})""")

        open_tracker("zz_new")
        f = form()
        check("the script list starts with None", f["options"][0] == "" and "zz_aaa" in f["options"], f["options"][:3])
        check("a new tracker opens with no script selected", f["script"] == "", f)
        check("its action is off", f["enabled"] is False and f["canEnable"] is False, f)
        pg.click("#btn-tracker-save")
        pg.wait_for_timeout(600)
        check("saving it stores no action", mine()["zz_new"]["actions"] == [], mine()["zz_new"]["actions"])

        open_tracker("zz_new")
        pg.select_option("#trk-script", "zz_aaa")
        check("choosing a script does not arm it", form()["enabled"] is False and form()["canEnable"] is True, form())
        pg.click("#btn-tracker-save")
        pg.wait_for_timeout(600)
        acts = mine()["zz_new"]["actions"]
        check("a chosen script is saved but still off", len(acts) == 1 and acts[0]["command"] == "zz_aaa"
              and acts[0]["enabled"] is False, acts)

        open_tracker("zz_armed")
        f = form()
        check("an armed tracker shows its own script, edge and Enabled",
              f["script"] == "zz_bbb" and f["enabled"] is True, f)
        open_tracker("zz_new")
        check("script does not carry over from the previous tracker", form()["script"] == "zz_aaa", form())
        pg.select_option("#trk-script", "")
        check("clearing the script unticks and disables Enabled", form()["enabled"] is False and form()["canEnable"] is False, form())
        pg.click("#btn-tracker-save")
        pg.wait_for_timeout(600)
        check("clearing the script removes the action", mine()["zz_new"]["actions"] == [], mine()["zz_new"]["actions"])
        check("no page errors", not errs, errs)
        browser.close()
finally:
    api("PUT", "/api/trackers", {"trackers": original})
    for n in ("zz_aaa", "zz_bbb"):
        try:
            urllib.request.urlopen(urllib.request.Request(BASE + f"/api/scripts/{n}", method="DELETE"), timeout=10)
        except Exception:
            pass

print("\nFAILED: " + ", ".join(fails) if fails else "\nall ok")
sys.exit(1 if fails else 0)
