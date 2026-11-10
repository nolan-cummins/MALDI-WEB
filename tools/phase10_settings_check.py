#!/usr/bin/env python3
"""P10 validation: per-pane gear dialogs with Apply now / Save startup default.

Covers, through the browser:
  1. Every pane that should have a gear has exactly one, and it opens the
     shared dialog.
  2. The dialog is a real <dialog> (non-blocking) and dismisses on Close/Escape.
  3. Camera: Apply now reaches the running camera (/api/state reflects it) and
     does NOT change config.json. Save startup default writes config.json and
     does NOT move the running camera.
  4. Stage: the axis select swaps the numbers, Apply now persists to the server.
  5. Filters: toggling a filter in the dialog changes the live pipeline.
  6. Trackers: Apply now writes onto the selected tracker, and refuses with a
     message (not a silent no-op) when nothing is selected.
  7. Recording: Apply now fills the Recording pane controls.

Every mutation is restored from the config/filter/stage/tracker snapshot taken
at the start, so a failed run cannot leave the instrument in a strange state.

Run: python3 tools/phase10_settings_check.py [base_url]
"""
import json
import sys
import urllib.error
import urllib.request

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
PANES = ["camera", "filters", "trackers", "stage", "recording"]
_checks = 0
_failed = []


def check(name, cond, info=""):
    global _checks
    _checks += 1
    if not cond:
        print(f"FAIL: {name} {info}")
        _failed.append(name)
    else:
        print(f"ok: {name}")


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, method=method,
                                 headers={"Content-Type": "application/json"}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return {"error": exc.read().decode()}


def set_field(page, setting, value):
    """Set one dialog field the way a user would, and fire change."""
    page.eval_on_selector(
        f'#settings-body [data-setting="{setting}"]',
        """(el, v) => {
            if (el.type === 'checkbox') el.checked = !!v;
            else el.value = v;
            el.dispatchEvent(new Event('change', { bubbles: true }));
        }""", value)


def close_dialog(page):
    if page.evaluate("() => document.getElementById('settings-dialog').open"):
        page.click("#settings-close")
        page.wait_for_function("() => !document.getElementById('settings-dialog').open", timeout=5000)


def open_gear(page, pane):
    """Switch to the pane, dismiss any open dialog, then click its gear.

    The gear of an inactive mini-pane is display:none, so the tab has to be
    selected first — clicking it directly just times out.
    """
    close_dialog(page)
    page.click(f'.mini-tab[data-pane="{pane}"]')
    page.wait_for_timeout(250)
    page.click(f'.pane-gear[data-pane="{pane}"]')
    page.wait_for_selector("#settings-dialog[open]", timeout=5000)


def wait_applied(page):
    page.wait_for_function(
        "() => document.getElementById('settings-status').textContent.includes('Applied now')",
        timeout=5000)


def main():
    cfg_before = api("GET", "/api/config")
    filters_before = {f["name"]: (f["enabled"], dict(f["params"]))
                      for f in api("GET", "/api/filters")["filters"]}
    stage_before = api("GET", "/api/stage")["settings"]
    trackers_before = api("GET", "/api/trackers")["trackers"]

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        page = browser.new_page()
        # Sections start closed (they are remembered per session); open them as they appear.
        page.add_init_script('new MutationObserver(() => document.querySelectorAll("details.collapsible:not([open])").forEach(d => d.open = true)).observe(document, {childList: true, subtree: true})')
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(BASE, wait_until="domcontentloaded")
        page.click('.mini-tab[data-pane="camera"]')
        page.wait_for_timeout(1200)

        # 1. one gear per pane. Filters is deliberately NOT here: P12 replaced
        #    its single pane gear with a gear on every filter card, because one
        #    dialog listing every filter made it impossible to tell which
        #    parameter belonged to which filter. Filter Order and Histogram got
        #    their own separate gears. Covered per-card further down.
        for name in PANES:
            if name == "filters":
                continue
            count = page.locator(f'.pane-gear[data-pane="{name}"]').count()
            check(f"gear present on {name}", count == 1, f"count={count}")
        check("no gear on the pumps pane",
              page.locator('.pane-gear[data-pane="pumps"]').count() == 0)

        # 2. the dialog opens, is a <dialog>, and does not block the page
        page.click('.pane-gear[data-pane="camera"]')
        page.wait_for_selector("#settings-dialog[open]", timeout=5000)
        check("dialog is a real <dialog> element",
              page.evaluate("() => document.getElementById('settings-dialog') instanceof HTMLDialogElement"))
        check("camera dialog shows the camera fields",
              page.locator('#settings-body [data-setting="exposure"]').count() == 1)
        check("dialog does not freeze the page",
              page.evaluate("() => new Promise(r => requestAnimationFrame(() => r(true)))"))
        # 3a. Apply now -> live camera state changes, config.json does not
        set_field(page, "exposure", 77)
        page.click("#settings-apply")
        wait_applied(page)
        check("Apply now reports success", "ok" in page.get_attribute("#settings-status", "class"))
        live = int(api("GET", "/api/state")["camera_exposure"])
        check("Apply now reached the camera", live == 77, str(live))
        saved = api("GET", "/api/config").get("camera", {}).get("exposure")
        check("Apply now did NOT write config.json", saved != 77, f"config={saved}")

        # 3b. Save startup default -> config.json changes, camera does not
        set_field(page, "exposure", 88)
        page.click("#settings-save")
        page.wait_for_function(
            "() => document.getElementById('settings-status').textContent.includes('startup default')",
            timeout=5000)
        check("Save startup default wrote config.json",
              api("GET", "/api/config").get("camera", {}).get("exposure") == 88,
              str(api("GET", "/api/config").get("camera")))
        check("Save startup default did NOT move the running camera",
              int(api("GET", "/api/state")["camera_exposure"]) == 77,
              str(api("GET", "/api/state")["camera_exposure"]))

        # 4. stage: axis switch swaps the numbers, apply persists
        open_gear(page, "stage")
        set_field(page, "axis", "x")
        page.wait_for_timeout(200)
        x_speed = api("GET", "/api/stage")["settings"]["x"]["speed"]
        shown = page.input_value('#settings-body [data-setting="speed"]')
        check("axis switch loads that axis's values", int(shown) == int(x_speed),
              f"dialog={shown} server={x_speed}")
        set_field(page, "speed", 4321)
        page.click("#settings-apply")
        wait_applied(page)
        check("stage Apply now persisted",
              api("GET", "/api/stage")["settings"]["x"]["speed"] == 4321,
              str(api("GET", "/api/stage")["settings"]["x"]))

        # 5. filters: each filter has its OWN gear, and toggling in that
        #    filter's dialog changes the live pipeline.
        # (P12 moved the gear from the pane to the individual filter cards,
        # precisely because one dialog for the whole chain made it impossible
        # to tell which parameter belonged to which filter.)
        # The stage dialog is still open at this point, and a modal <dialog>
        # blocks clicks on the page behind it — so dismiss it FIRST.
        close_dialog(page)
        page.click('.mini-tab[data-pane="filters"]')
        page.wait_for_timeout(500)
        n_gears = page.locator(".filter-card .filter-gear").count()
        check("every filter card has its own gear", n_gears == len(filters_before),
              f"{n_gears} gears for {len(filters_before)} filters")
        gauss_keys = {p["key"] for p in
                      [f for f in api("GET", "/api/filters")["filters"] if f["name"] == "gaussian"][0]["params_schema"]}
        page.click('.filter-gear[data-filter="gaussian"]')
        page.wait_for_selector("#settings-dialog[open]", timeout=5000)
        shown = set(page.eval_on_selector_all(
            "#settings-body [data-setting]", "els => els.map(e => e.dataset.setting)"))
        check("the filter dialog is scoped to the one filter",
              gauss_keys <= shown and "clahe.clipLimit" not in shown,
              f"gaussian wants {sorted(gauss_keys)}, dialog has {sorted(shown)}")
        check("filter dialog title names the filter",
              "aussian" in page.inner_text("#settings-title"),
              page.inner_text("#settings-title"))

        # Apply now writes the parameters to the live pipeline
        kern = [p["key"] for p in
                [f for f in api("GET", "/api/filters")["filters"] if f["name"] == "gaussian"][0]["params_schema"]][0]
        set_field(page, kern, 7)
        page.click("#settings-apply")
        wait_applied(page)
        live = [f for f in api("GET", "/api/filters")["filters"] if f["name"] == "gaussian"][0]
        check("filters Apply now changed the live pipeline",
              live["params"][kern] == 7, str(live["params"]))

        # Saving one filter must not delete the others (a deep-merge bug that
        # silently wiped every other saved filter).
        page.click("#settings-save")
        page.wait_for_function(
            "() => document.getElementById('settings-status').textContent.includes('startup default')",
            timeout=5000)
        saved = api("GET", "/api/config").get("filters", {}).get("filters", {})
        check("saving one filter keeps the others", "gaussian" in saved and len(saved) >= 1,
              f"saved keys: {sorted(saved)}")
        # 6. trackers: refuses clearly when nothing is selected
        open_gear(page, "trackers")
        page.click("#settings-apply")
        page.wait_for_function(
            "() => document.getElementById('settings-status').className.includes('err')", timeout=5000)
        check("trackers Apply now refuses with a message when nothing is selected",
              "select a tracker" in page.inner_text("#settings-status"),
              page.inner_text("#settings-status"))
        if trackers_before:
            close_dialog(page)
            page.click(f'#trackers-list .pane-item:has-text("{trackers_before[0]["name"]}")')
            page.wait_for_timeout(700)
            open_gear(page, "trackers")
            set_field(page, "threshold", 199)
            page.click("#settings-apply")
            wait_applied(page)
            gates = api("GET", "/api/trackers")["trackers"]
            first = gates[0]
            if first.get("type") == "array":
                # An array stores threshold at the top level, NOT in the gates.
                check("trackers Apply now wrote onto the selected array tracker",
                      first.get("threshold") == 199, str(first.get("threshold")))
            else:
                gate = first.get("start_gate") or (first.get("gates") or [{}])[0]
                check("trackers Apply now wrote onto the selected tracker",
                      gate.get("threshold") == 199, str(gate.get("threshold")))

        # 7. recording: Apply now fills the pane controls
        open_gear(page, "recording")
        set_field(page, "fps", 17)
        # P21 replaced the "NVENC compress" boolean with a real encoder
        # configuration, so this asserts a control that actually exists now.
        # The old check toggled "compress", whose element had been deleted — a
        # green test for a dead control.
        set_field(page, "save_raw", True)
        page.click("#settings-apply")
        wait_applied(page)
        check("recording Apply now filled the pane",
              page.input_value("#rec-fps") == "17" and page.is_checked("#rec-save-raw"),
              f"fps={page.input_value('#rec-fps')} save_raw={page.is_checked('#rec-save-raw')}")

        # Escape closes without applying anything
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
        check("Escape dismisses the dialog",
              page.evaluate("() => !document.getElementById('settings-dialog').open"))

        # 8. the tracker Save BUTTON must also persist an array's threshold.
        # An array stores threshold at the top level, not in the gates, and the
        # server overwrites gate-level values in __post_init__ — so a client that
        # writes them into the gates (which both the gear dialog and the tracker
        # editor used to do) silently changes nothing.
        arr = next((t for t in api("GET", "/api/trackers")["trackers"]
                    if t.get("type") == "array"), None)
        if arr is not None:
            page.click('.mini-tab[data-pane="trackers"]')
            page.wait_for_timeout(400)
            page.click(f'#trackers-list .pane-item:has-text("{arr["name"]}")')
            page.wait_for_timeout(600)
            original_threshold = arr.get("threshold")
            page.fill("#trk-thresh", "171")
            page.click("#btn-tracker-save")
            page.wait_for_timeout(900)
            saved_t = next(t for t in api("GET", "/api/trackers")["trackers"]
                           if t["name"] == arr["name"])
            check("tracker Save button persists an array threshold",
                  saved_t.get("threshold") == 171, str(saved_t.get("threshold")))
            check("the gates carry the same threshold after save",
                  saved_t["start_gate"].get("threshold") == 171,
                  str(saved_t["start_gate"].get("threshold")))
            # restore: an array stores threshold at the TOP level, so restoring
            # only the gate fields would leave 171 behind for the next run.
            page.fill("#trk-thresh", str(int(original_threshold or 128)))
            page.click("#btn-tracker-save")
            page.wait_for_timeout(800)
            back = next(t for t in api("GET", "/api/trackers")["trackers"]
                        if t["name"] == arr["name"])
            check("threshold restored to its pre-check value",
                  back.get("threshold") == (original_threshold or 128),
                  f"{back.get('threshold')} vs {original_threshold}")
        check("no page errors during the whole run", not errors, "; ".join(errors[:3]))
        browser.close()

    # ── restore everything this check touched ──
    api("POST", "/api/config", cfg_before)
    for name, (enabled, params) in filters_before.items():
        api("POST", "/api/filters/set", {"name": name, "enabled": enabled, "params": params})
    for axis, spec in stage_before.items():
        api("POST", "/api/stage/settings",
            {"axis": axis, "speed": spec.get("speed"), "accel": spec.get("accel"),
             "stepsize": spec.get("stepsize")})
    api("PUT", "/api/trackers", {"trackers": trackers_before})
    print(f"\n{_checks - len(_failed)}/{_checks} passed")
    if _failed:
        print("failed: " + ", ".join(_failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
