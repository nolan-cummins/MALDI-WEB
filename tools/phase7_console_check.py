#!/usr/bin/env python3
"""P7 validation: Console tab replaces Config, and it actually works.

Behavioral, not source-grep. Covers:
  1. The nav exposes Console and no longer exposes Config.
  2. /ws/console delivers history and streams live entries into the feed.
  3. A command typed into the input is executed by the shared dispatcher and the
     resulting log line appears in the feed.
  4. Command history recalls on ArrowUp; the palette filters and fills the input.
  5. Category filter narrows the feed.
  6. Clear empties the feed.

Runs under system python3 (Playwright is a testing tool, never a project dependency).
Exits non-zero if any assertion fails.
"""
import json
import sys
import urllib.error
import urllib.request

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"

_checks = 0
_failed = []


def check(name, cond, info=""):
    global _checks
    _checks += 1
    if not cond:
        print(f"FAIL: {name} {info}")
        _failed.append(name)
    else:
        print(f"ok: {name} {info}".rstrip())


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, method=method, headers={"Content-Type": "application/json"}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode() or "{}")


def feed_text(page):
    return page.inner_text("#console-feed")


def rows(page):
    return len(page.query_selector_all("#console-feed .log-row"))


def seed_log():
    """Emit one real log entry so the WS replay has something to deliver.

    Uses the public console endpoint rather than poking the log ring, so the
    seeded line is exactly the shape a real command produces.
    """
    req = urllib.request.Request(
        BASE + "/api/console/command", method="POST",
        headers={"Content-Type": "application/json"},
        data=json.dumps({"input": "wait ms=1"}).encode())
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as exc:  # non-fatal: the assertion below will report it
        print(f"note: could not seed log ({exc})")


def main():
    catalog = api("GET", "/api/commands").get("commands", [])
    check("command catalog is non-empty", bool(catalog), str(len(catalog)))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path="/usr/bin/chromium",
            args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page(viewport={"width": 1500, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console",
                lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(BASE + "/", wait_until="domcontentloaded")
        page.wait_for_selector('.tab[data-tab="console"]', timeout=10000)

        # --- 1. tab swap ---
        tabs = page.eval_on_selector_all(".tab", "els => els.map(e => e.dataset.tab)")
        check("nav has no config tab", "config" not in tabs, str(tabs))
        check("nav has console tab", "console" in tabs, str(tabs))
        check("config section removed", page.locator("#tab-config").count() == 0)

        # Seed the log ring before asserting on the replay.
        # Step 6 of this check clicks Clear, which deletes the *server-side*
        # history too — so on a second run there is nothing left to replay and
        # "feed received history" fails. That is the test being non-idempotent,
        # not a Console defect. Emit a real event first so there is always
        # something to replay.
        seed_log()

        page.click('.tab[data-tab="console"]')
        page.wait_for_selector("#console-feed", state="visible", timeout=10000)
        page.wait_for_timeout(1500)  # let the WS deliver its replay

        # --- 2. history replay arrived ---
        history = feed_text(page)
        check("feed received history", len(history.strip()) > 0, repr(history[:80]))

        # --- 3. run a real command and see it land ---
        before = rows(page)
        page.fill("#console-input", "set_pressure channel=1 pressure=123")
        page.press("#console-input", "Enter")
        page.wait_for_timeout(1200)
        after_text = feed_text(page)
        check("command echoed into the feed", "set_pressure" in after_text,
              repr(after_text[-160:]))
        check("input cleared after run", page.input_value("#console-input") == "",
              page.input_value("#console-input"))
        check("status reports the run", "Ran" in page.inner_text("#console-status"),
              page.inner_text("#console-status"))
        check("feed grew after the command", rows(page) > before, f"{before} -> {rows(page)}")

        # --- 4. history recall + palette ---
        page.press("#console-input", "ArrowUp")
        page.wait_for_timeout(150)
        check("ArrowUp recalls the last command",
              page.input_value("#console-input") == "set_pressure channel=1 pressure=123",
              page.input_value("#console-input"))

        total_cmds = len(page.query_selector_all("#console-command-list button"))
        check("palette lists the catalog", total_cmds == len(catalog),
              f"{total_cmds} vs {len(catalog)}")
        page.fill("#console-palette-filter", "pressure")
        page.wait_for_timeout(200)
        filtered = len(page.query_selector_all("#console-command-list button"))
        check("palette filters", 0 < filtered < total_cmds, f"{filtered}/{total_cmds}")
        page.click("#console-command-list button")
        page.wait_for_timeout(150)
        check("palette click fills the input",
              page.input_value("#console-input") == "set_pressure",
              page.input_value("#console-input"))

        # --- 5. category filter narrows the feed ---
        cats = page.eval_on_selector_all(
            "#console-filter option", "els => els.map(e => e.value).filter(Boolean)")
        check("categories discovered from the feed", bool(cats), str(cats))
        all_rows = rows(page)
        # Pick the category with the FEWEST rows, not just the first. `cats` is
        # built from the categories present in the feed, and a category can hold
        # the MAJORITY of them — running phase15 first leaves a lot of history
        # behind, so cats[0] stopped being the smaller half and this failed for
        # reasons that had nothing to do with the filter.
        counts = page.evaluate("""() => {
            const rows = [...document.querySelectorAll('#console-feed .log-row')];
            const n = {};
            rows.forEach(r => { const c = r.querySelector('.log-cat');
                if (c) n[c.textContent] = (n[c.textContent] || 0) + 1; });
            return n; }""")
        cat = min(cats, key=lambda c: counts.get(c, 0))
        check("a minority category exists to filter down to",
              counts.get(cat, 0) < all_rows, f"{cat}: {counts.get(cat)}/{all_rows}")
        page.select_option("#console-filter", cat)
        page.wait_for_timeout(300)
        narrowed = rows(page)
        check("category filter narrows the feed", narrowed < all_rows,
              f"{narrowed}/{all_rows} (category {cat})")
        cats_in_feed = page.eval_on_selector_all(
            "#console-feed .log-cat", "els => [...new Set(els.map(e => e.textContent))]")
        check("only the chosen category remains", cats_in_feed == [cat],
              str(cats_in_feed))
        page.select_option("#console-filter", "")
        page.wait_for_timeout(200)

        # --- 6. clear empties the feed ---
        # The console is LIVE, so entries keep arriving after the click and the
        # feed is legitimately non-empty again a moment later. Asserting
        # rows()==0 therefore races the stream and fails intermittently for no
        # product reason. Mark the feed first and assert the marked entries are
        # gone, which is what "clear" actually promises.
        page.evaluate("""() => {
            const f = document.getElementById('console-feed');
            f.dataset.clearmark = '1';
            f.querySelectorAll('.log-row').forEach((r, i) => r.dataset.keepme = String(i));
        }""")
        page.click("#btn-console-clear")
        page.wait_for_timeout(700)
        survivors = page.eval_on_selector_all(
            "#console-feed .log-row[data-keepme]", "els => els.length")
        check("clear removes every entry that was on screen", survivors == 0,
              f"{survivors} pre-clear rows survived")

        check("no page errors", not errors, "; ".join(errors[:3]))
        browser.close()

    print(f"\n{_checks - len(_failed)}/{_checks} passed")
    if _failed:
        print("failed: " + ", ".join(_failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
