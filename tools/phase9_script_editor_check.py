#!/usr/bin/env python3
"""P9 validation: the Scripts tab is a real JSON editor, not a bare textarea.

Covers, all through the browser:
  1. CodeMirror is mounted over the textarea (JSON mode, line numbers, lint gutter).
  2. Opening a script fills the EDITOR (not a stale textarea mirror).
  3. Malformed JSON produces a red lint marker, pointed at the real position.
  4. An unknown command name is underlined and the tooltip says
     "Did you mean <real command>?" -- a suggestion that is actually in the
     registry, not a hardcoded string.
  5. A valid script of known commands produces NO markers.
  6. Lint re-runs on a real keystroke (not only on programmatic setValue).
  7. The palette inserts at the cursor and leaves the document valid JSON.
  8. Save persists what the editor holds, verified by reading it back from the API.
  9. The textarea fallback still works with the vendored assets blocked.
 10. The script list is metadata only -- no per-script body parse on tab open.

Run: python3 tools/phase9_script_editor_check.py [base_url]
Restores everything it touches (the test script is deleted on the way out).
"""
import json
import sys
import urllib.error
import urllib.request

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
TEST_SCRIPT = "phase9_editor_check"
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


def annotations(page):
    """How many lint marks/markers the editor is currently rendering."""
    return page.evaluate("""() => ({
        marks: document.querySelectorAll('#scripts-editor-pane .CodeMirror-lint-mark-error').length,
        markers: document.querySelectorAll('#scripts-editor-pane .CodeMirror-lint-marker').length,
    })""")


def messages(page):
    """Hover a lint marker and read the tooltip the operator actually sees.

    The annotation object lives on the CodeMirror mark, not on the DOM node, so
    reading it off the element asserts nothing about what is rendered.
    """
    marker = page.locator("#scripts-editor-pane .CodeMirror-lint-marker-error").first
    if marker.count() == 0:
        return []
    marker.hover()
    page.wait_for_timeout(250)
    tip = page.locator(".CodeMirror-lint-tooltip")
    return [tip.inner_text()] if tip.count() else []


def set_doc(page, text):
    page.evaluate("t => { const cm = window.MALDI_SCRIPT_EDITOR; cm.setValue(t); cm.focus(); }", text)


def main():
    registry = {c["name"] for c in api("GET", "/api/commands").get("commands", [])}
    check("registry is non-empty", bool(registry), str(sorted(registry)[:3]))
    api("DELETE", f"/api/scripts/{TEST_SCRIPT}")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        page = browser.new_page()
        # A throw inside a click/change handler is invisible to every DOM
        # assertion: the handler just stops and the UI keeps its last good state.
        # Collect them and assert none happened.
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(BASE, wait_until="domcontentloaded")
        page.click('.tab[data-tab="scripts"]')
        page.wait_for_selector("#scripts-editor-pane .CodeMirror", timeout=10000)

        # 1. editor mounted, textarea demoted to a hidden mirror
        check("CodeMirror mounted", page.locator("#scripts-editor-pane .CodeMirror").count() == 1)
        check("textarea hidden by the editor", not page.locator("#script-editor").is_visible())
        check("JSON mode active",
              page.evaluate("() => window.MALDI_SCRIPT_EDITOR.getOption('mode').json === true"))
        check("lint gutter present", annotations(page)["markers"] >= 0
              and page.locator("#scripts-editor-pane .CodeMirror-lint-markers").count() == 1)

        # 2. opening a script fills the editor
        api("PUT", f"/api/scripts/{TEST_SCRIPT}",
            {"commands": [{"set_pressure": {"channel": 1, "pressure": 42}}, {"wait": 25}]})
        api("GET", f"/api/scripts/{TEST_SCRIPT}")   # warm the server-side cache
        page.click(".tab[data-tab='control']")
        page.click(".tab[data-tab='scripts']")
        page.click(f'#scripts-list .pane-item:has-text("{TEST_SCRIPT}")')
        page.wait_for_function("n => document.getElementById('script-name').value === n",
                               arg=TEST_SCRIPT, timeout=5000)
        doc = page.evaluate("() => window.MALDI_SCRIPT_EDITOR.getValue()")
        check("open fills the editor", '"pressure": 42' in doc, doc[:60])
        check("mirror is not what the UI reads",
              page.evaluate("() => document.getElementById('script-editor').value !== "
                            "window.MALDI_SCRIPT_EDITOR.getValue()"))
        # 3. malformed JSON -> a red underline in the editor
        set_doc(page, '[\n  {"wait": 500},\n  {"wait": }\n]')
        page.wait_for_timeout(900)
        a = annotations(page)
        check("malformed JSON is underlined", a["marks"] >= 1, str(a))
        check("lint marker rendered", a["markers"] >= 1, str(a))
        check("syntax error is reported", any(m for m in messages(page)), str(messages(page)))

        # 4. unknown command -> underline + a suggestion that exists in the registry
        set_doc(page, '[{"set_presure": {"channel": 1, "pressure": 10}}]')
        page.wait_for_timeout(900)
        msgs = messages(page)
        check("unknown command is underlined", bool(msgs), str(msgs))
        check("suggestion is offered", any("Did you mean" in m for m in msgs), str(msgs))
        suggested = ""
        for m in msgs:
            if "Did you mean" in m:
                parts = m.split('"')
                suggested = parts[3] if len(parts) > 3 else ""
        check("suggestion exists in the registry", suggested in registry,
              f"{suggested!r} not in {sorted(registry)}")

        # 5. a valid script of known commands is clean
        set_doc(page, '[{"set_pressure": {"channel": 1, "pressure": 10}}, {"wait": 5}]')
        page.wait_for_timeout(900)
        check("valid script has no markers", annotations(page)["marks"] == 0, str(annotations(page)))

        # 6. a real keystroke re-lints (proves lintOnChange, not just setValue)
        set_doc(page, "[]")
        page.evaluate("() => window.MALDI_SCRIPT_EDITOR.focus()")
        page.keyboard.press("End")
        page.keyboard.type("x")          # "[]x" is a syntax error
        page.wait_for_timeout(900)
        check("keystroke re-lints", annotations(page)["marks"] >= 1, str(annotations(page)))

        # 7. the palette inserts at the cursor and leaves valid JSON
        set_doc(page, "[]")
        page.evaluate("() => window.MALDI_SCRIPT_EDITOR.setCursor({line: 0, ch: 1})")
        page.fill("#script-palette-filter", "loop")
        page.wait_for_timeout(150)
        check("palette filters to one command",
              page.locator("#script-command-list button").count() == 1,
              str(page.locator("#script-command-list button").count()))
        page.click("#script-command-list button")
        doc = page.evaluate("() => window.MALDI_SCRIPT_EDITOR.getValue()")
        check("palette inserted the command", '"loop"' in doc, doc[:80])
        try:
            parsed = json.loads(doc)
            check("inserted document is valid JSON", isinstance(parsed, list) and len(parsed) == 1)
        except Exception as exc:
            check("inserted document is valid JSON", False, f"{exc}: {doc[:120]}")
        # a second insert must add the separating comma, not concatenate. The
        # cursor goes just inside the closing bracket, which is where an
        # operator clicking at the end of the array lands.
        page.evaluate("() => { const cm = window.MALDI_SCRIPT_EDITOR; "
                      "cm.setCursor({line: cm.lineCount() - 1, ch: 0}); }")
        page.fill("#script-palette-filter", "zero_pressure")
        page.wait_for_timeout(150)
        page.click("#script-command-list button")
        doc = page.evaluate("() => window.MALDI_SCRIPT_EDITOR.getValue()")
        try:
            check("two inserts stay valid JSON", len(json.loads(doc)) == 2, doc[:200])
        except Exception as exc:
            check("two inserts stay valid JSON", False, f"{exc}: {doc[:200]}")

        # 7b. a palette click lands where the cursor is, snapped to a boundary
        # between commands so the document stays valid JSON
        def insert_at(doc_text, index, cmd="zero_pressure"):
            set_doc(page, doc_text)
            page.evaluate("(i) => { const cm = window.MALDI_SCRIPT_EDITOR; cm.setCursor(cm.posFromIndex(i)); }", index)
            page.fill("#script-palette-filter", cmd)
            page.wait_for_timeout(150)
            page.click("#script-command-list button")
            out = page.evaluate("() => window.MALDI_SCRIPT_EDITOR.getValue()")
            names = [list(c)[0] for c in json.loads(out)]
            caret = page.evaluate("() => { const cm = window.MALDI_SCRIPT_EDITOR; "
                                  "return cm.indexFromPos(cm.getCursor()); }")
            return out, names, caret

        base = '[{"wait": 1}, {"wait": 2}, {"wait": 3}]'
        inside2 = base.index('"wait": 2') + 3        # inside the second command
        out, names, caret = insert_at(base, inside2)
        check("cursor inside a command inserts after it", names == ["wait", "wait", "zero_pressure", "wait"], str(names))
        check("caret ends after the inserted command", out[:caret].rstrip().endswith("}") and
              out[:caret].count("zero_pressure") == 1 and out[caret:].lstrip().startswith(","), out[caret - 20:caret + 10])
        out, names, _ = insert_at(base, base.index("}, {") + 2)            # right after the first comma
        check("cursor between commands inserts exactly there", names == ["wait", "zero_pressure", "wait", "wait"], str(names))
        out, names, _ = insert_at(base, 0)
        check("cursor before the first command inserts at the top", names == ["zero_pressure", "wait", "wait", "wait"], str(names))
        out, names, _ = insert_at(base, len(base))
        check("cursor past the end appends", names == ["wait", "wait", "wait", "zero_pressure"], str(names))
        out, names, _ = insert_at("[]", 1)
        check("cursor in an empty array fills it", names == ["zero_pressure"], str(names))
        out, names, _ = insert_at('[{"loop": {"count": 2, "commands": [{"wait": 5}]}}, {"wait": 9}]', 40)
        check("cursor inside a nested command inserts after the outer one",
              names == ["loop", "zero_pressure", "wait"], str(names))

        # 8. save persists what the EDITOR holds
        page.fill("#script-name", TEST_SCRIPT)
        set_doc(page, '[{"zero_pressure": {"channel": 2}}, {"wait": 1}]')
        page.click("#btn-script-save")
        page.wait_for_function(
            "() => document.getElementById('script-msg').textContent === 'Saved'", timeout=5000)
        stored = api("GET", f"/api/scripts/{TEST_SCRIPT}").get("script")
        check("save round-trips through the API",
              stored == [{"zero_pressure": {"channel": 2}}, {"wait": 1}], str(stored))
        bad = api("PUT", f"/api/scripts/{TEST_SCRIPT}", {"commands": [{"set_presure": {"channel": 1}}]})
        check("server still rejects unknown commands", "error" in bad, str(bad)[:120])

        # 10. the list is metadata only -- this is the switch-script lag fix
        listing = api("GET", "/api/scripts")
        check("script list carries no bodies",
              all("script" not in s for s in listing.get("scripts", [])), str(listing)[:160])

        # 9. fallback: block the vendored editor, the tab must still work
        page2 = browser.new_page()
        page2.route("**/vendor/codemirror/**", lambda route: route.abort())
        page2.goto(BASE, wait_until="domcontentloaded")
        page2.click('.tab[data-tab="scripts"]')
        page2.wait_for_timeout(600)
        check("fallback: textarea visible without CodeMirror",
              page2.locator("#script-editor").is_visible())
        page2.fill("#script-editor", '[{"wait": 7}]')
        page2.fill("#script-name", TEST_SCRIPT)
        page2.click("#btn-script-save")
        page2.wait_for_function(
            "() => document.getElementById('script-msg').textContent === 'Saved'", timeout=5000)
        stored = api("GET", f"/api/scripts/{TEST_SCRIPT}").get("script")
        check("fallback: save still works", stored == [{"wait": 7}], str(stored))
        browser.close()

    check("no page errors during the whole run", not errors, "; ".join(errors[:3]))
    api("DELETE", f"/api/scripts/{TEST_SCRIPT}")
    print(f"\n{_checks - len(_failed)}/{_checks} passed")
    if _failed:
        print("failed: " + ", ".join(_failed))
        sys.exit(1)


if __name__ == "__main__":
    main()

