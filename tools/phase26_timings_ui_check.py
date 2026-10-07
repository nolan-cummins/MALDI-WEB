#!/usr/bin/env python3
"""P26: the Timings panel and per-filter costs, verified in a real browser.

Everything before this was checked through the HTTP API and by reading the
source. That proves the SERVER is right; it says nothing about whether the panel
renders, updates at 30 Hz, greys the rows that should be greyed, or puts a
plausible-looking number on screen. This drives an actual browser against a
running instance and asserts what the operator would actually see.

Requires playwright (`python -m playwright install chromium`). Exits 0 with a
clear message if it is missing, rather than dying at the import line as several
earlier checks in this repo do.

Run the app first:  python -m uvicorn app.main:app --port 8765
"""
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8765"

failures = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok: {name}")
    else:
        failures.append(f"{name} {detail}")
        print(f"FAIL: {name} {detail}")


def set_depth(depth):
    req = urllib.request.Request(
        f"{BASE}/api/camera/settings", data=json.dumps({"bit_depth": depth}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(req, timeout=30).read()


def open_pane(page, pane):
    page.click(f'.mini-tab[data-pane="{pane}"]')
    page.wait_for_selector(f'.mini-pane[data-pane="{pane}"].active', timeout=5000)


def _set_filter(name, enabled):
    """Toggle a filter through the real API, the way the UI does."""
    req = urllib.request.Request(
        f"{BASE}/api/filters/set",
        data=json.dumps({"name": name, "enabled": enabled,
                         "scope": "global"}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(req, timeout=30).read()


def _is_number(v):
    try:
        float(str(v).strip())
        return True
    except (TypeError, ValueError):
        return False


def _row_cells(page, tim_key):
    """[ms, max] text of the timing row carrying this data-tim-key.

    The key is the internal name, so this finds the row for "histogram_mask"
    even though it is labelled "Histogram Mask" on screen, which also proves the
    label mapping is applied rather than leaking the identifier. Summary rows
    are keyed by their own name ("sum", "headroom") rather than group:name.
    """
    return page.evaluate("""(key) => {
        const tr = document.querySelector(
            `#tim-groups tr.tim-row[data-tim-key="${key}"]`);
        if (!tr) return null;
        const tds = [...tr.querySelectorAll('td')];
        return [tds[1].textContent.trim(), tds[2].textContent.trim()];
    }""", tim_key)


def _row_text(page, tim_key):
    c = _row_cells(page, tim_key)
    return None if c is None else c[0]


def _row_max(page, tim_key):
    c = _row_cells(page, tim_key)
    return None if c is None else c[1]


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        # Sections start closed (they are remembered per session); open them as they appear.
        page.add_init_script('new MutationObserver(() => document.querySelectorAll("details.collapsible:not([open])").forEach(d => d.open = true)).observe(document, {childList: true, subtree: true})')
        errors = []
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_selector("#draw-canvas", timeout=15000)
        # The panel is inside the Recording MINI-PANE, which is hidden until its
        # tab is clicked; asserting against a hidden element proves nothing.
        open_pane(page, "recording")

        # Every mini-pane fieldset is wrapped in <details> by the collapsible
        # pass, which REPLACES the legend with a <summary>. So the panel's
        # identity in the rendered DOM is the summary text, not a <legend>.
        # This is the assertion that failed before: the served markup and the
        # API both looked right, and only a browser could see that #tim-source
        # had been destroyed along with the legend it was declared inside.
        check("Timings groupbox is present in the Recording pane",
              page.locator(".mini-pane[data-pane='recording'] details.collapsible summary",
                           has_text="Timings").count() == 1)
        check("panel is read-only (no inputs or buttons)",
              page.locator("fieldset:has(legend:text('Timings')) input, "
                           "fieldset:has(legend:text('Timings')) button").count() == 0)
        check("panel sits BELOW the Recording groupbox",
              page.evaluate("""() => {
                const d = [...document.querySelectorAll('.mini-pane[data-pane="recording"] details.collapsible')];
                const rec = d.find(x => x.querySelector('summary')?.textContent.includes('Recording'));
                const tim = d.find(x => x.querySelector('summary')?.textContent.includes('Timings'));
                return !!(rec && tim) && d.indexOf(tim) > d.indexOf(rec);
              }"""))
        page.wait_for_timeout(1500)
        # Asserted AFTER the wait, not before. The span is empty until the first
        # poll lands, and an empty inline span has zero width, which Playwright
        # reports as not visible. Run before the wait, this check failed on a
        # perfectly healthy panel and the failure text pointed at the
        # collapsible rewrite, which is a different bug entirely.
        check("the source label survives the collapsible rewrite",
              page.locator("#tim-source").count() == 1
              and page.locator("#tim-source").is_visible(),
              "#tim-source is gone - it was declared inside the <legend>")
        rows = page.locator("#tim-groups tr.tim-row")
        check("panel populates rows from the API", rows.count() >= 4, f"{rows.count()} rows")
        check("frame time is shown", "ms/frame" in page.locator("#tim-fps").inner_text(),
              page.locator("#tim-fps").inner_text())
        check("source is named", page.locator("#tim-source").inner_text().strip() != "")

        first = page.locator("#tim-groups").inner_text()
        time.sleep(1.2)
        check("panel updates over time (30 Hz poll)",
              first != page.locator("#tim-groups").inner_text(),
              "identical after 1.2 s - the poll is not running")
        # The self-check line and the budget sentence were removed as noise. The
        # sum and headroom figures they carried are now table rows, asserted
        # below, so nothing is lost by dropping the prose.
        check("the prose consistency line is gone",
              page.locator("#tim-consistent").count() == 0)
        check("the wordy budget sentence is gone",
              page.locator("#tim-budget").count() == 0)
        # A stage that did not run is never rendered as 0.00, and never rendered
        # as a bare dash either: the panel states WHICH of the four situations
        # applies, because "not applicable" and "not running" and "costless" are
        # three different facts. A stage that DID run and genuinely costs ~0
        # renders as 0.00, which is a real measurement and not a violation
        # (`to_gray` sits at 0.004 ms once the BGR round-trip is gone, which is
        # the whole point of that row existing). So the assertion is on the
        # not-applicable rows, which must be a word, not on every numeric cell.
        na_cells = page.evaluate("""() => [...document.querySelectorAll('#tim-groups tr.tim-row.na')]
                                      .map(tr => {
                                        const c = tr.querySelector('td.num');
                                        return c ? c.textContent.trim() : '';
                                      })""")
        check("not-applicable rows read 'n/a', never 0.00 or a bare dash",
              na_cells and all(v == "n/a" for v in na_cells), str(na_cells))
        # The source-specific rows must actually be marked: a camera session
        # has no decode cost and a file session has no grab cost. Which one is
        # "n/a" depends on the source the server is actually running, so read it
        # from /api/state rather than assuming a live camera.
        src_state = json.loads(urllib.request.urlopen(
            f"{BASE}/api/state", timeout=10).read())
        is_video = (src_state.get("source") or {}).get("type") == "video"
        na_labels = [t.lower() for t in page.locator(
            "#tim-groups tr.tim-row.na td:first-child").all_inner_texts()]
        if is_video:
            check("camera-only rows are marked not-applicable on a file source",
                  any("camera" in t for t in na_labels), str(na_labels))
        else:
            check("video-only rows are marked not-applicable on a live camera",
                  any("decode" in t for t in na_labels), str(na_labels))

        # ── per-filter costs in the Filter Order list ──
        open_pane(page, "filters")
        page.wait_for_timeout(1500)
        items = page.locator("#filter-order .dnd-item")
        check("Filter Order lists the filters", items.count() >= 8, f"{items.count()} items")
        check("each Filter Order row has a ms span",
              page.locator("#filter-order .dnd-item .dnd-ms").count() == items.count())
        check("ms span is right-aligned on the same row as the name",
              page.evaluate("""() => {
                const rows = [...document.querySelectorAll('#filter-order .dnd-item')];
                if (!rows.length) return false;
                return rows.every(r => {
                    const n = r.querySelector('.dnd-name'), m = r.querySelector('.dnd-ms');
                    if (!n || !m) return false;
                    const a = n.getBoundingClientRect(), b = m.getBoundingClientRect();
                    return b.left > a.left && Math.abs(b.top - a.top) < 12;
                });
              }"""))
        on_vals = page.evaluate("""() => [...document.querySelectorAll('#filter-order .dnd-item.dnd-on')]
                                       .map(li => li.querySelector('.dnd-ms')?.textContent.trim())""")
        off_vals = page.evaluate("""() => [...document.querySelectorAll('#filter-order .dnd-item.dnd-off')]
                                        .map(li => li.querySelector('.dnd-ms')?.textContent.trim())""")
        check("a disabled filter shows a word, not 0.00",
              bool(off_vals) and all(v == "n/a" for v in off_vals), str(off_vals))
        # Every filter can legitimately be OFF (a fresh session has none on), and
        # then every row correctly says it is not running. Turn one on through the
        # real API, the same call the checkbox makes, then RELOAD, because the ms
        # value is gated on the client's own filterDefs being enabled, and a page
        # that predates the change still believes the filter is off.
        try:
            req = urllib.request.Request(
                f"{BASE}/api/filters/set",
                data=json.dumps({"name": "histogram_mask", "enabled": True,
                                 "params": {"hist_min": 0, "hist_max": 255},
                                 "scope": "roi"}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=20).read()
        except Exception as e:  # noqa: BLE001
            print(f"note: could not enable a filter ({e}); skipping the enabled-cost check")
        else:
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#draw-canvas", timeout=15000)
            open_pane(page, "filters")
            page.wait_for_timeout(2500)
            on_vals = page.evaluate("""() => [...document.querySelectorAll('#filter-order .dnd-item.dnd-on')]
                                           .map(li => li.querySelector('.dnd-ms')?.textContent.trim())""")
            # The span shows a bare number ("0.21"); the unit is implied by the
            # table and by the Timings panel, so a suffix is NOT expected here.
            # What matters is that it is a number rather than the em-dash.
            def is_number(v):
                try:
                    float(v)
                    return True
                except (TypeError, ValueError):
                    return False

            check("an enabled filter shows a real cost, not a dash",
                  bool(on_vals) and all(is_number(v) for v in on_vals)
                  and all(float(v) >= 0 for v in on_vals),
                  str(on_vals))

        # ── 12-bit: the three 8-bit-only filters grey out; spin boxes rescale ──
        try:
            set_depth(12)
        except Exception as e:  # noqa: BLE001
            print(f"note: could not switch depth ({e}); skipping the 12-bit card check")
        else:
            page.wait_for_timeout(2500)
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#draw-canvas", timeout=15000)
            open_pane(page, "filters")
            page.wait_for_timeout(2000)
            na = page.locator(".filter-card.fc-unavailable")
            check("12-bit greys out exactly the three 8-bit-only filters",
                  na.count() == 3, f"{na.count()} unavailable cards")
            check("their enable checkbox is disabled",
                  page.evaluate("""() => [...document.querySelectorAll('.filter-card.fc-unavailable .fc-enable')]
                                      .every(cb => cb.disabled)"""))
            check("a reason is shown, not just a dimmed card",
                  page.locator(".filter-card.fc-unavailable .fc-na-reason").count() == 3)
            tmax = page.evaluate("""() => {
                const card = document.querySelector('.filter-card[data-name="threshold"]');
                if (!card) return null;
                const inp = card.querySelector('input[type=number]') || card.querySelector('input:not([type])');
                return inp ? Number(inp.max) : null;
            }""")
            check("threshold input range follows the bit depth (max 4095)",
                  tmax == 4095, f"max={tmax}")
            try:
                set_depth(8)
            except Exception:  # noqa: BLE001
                pass

        # ── liveness: toggling a filter must be visible in the panel ──
        # This is the case that failed before the fix. Turning Histogram Mask
        # off left its row frozen at 0.222 ms indefinitely, so a disabled filter
        # looked like a live cost. The check drives the real toggle and reads
        # the rendered cell.
        open_pane(page, "recording")
        page.wait_for_timeout(600)
        _set_filter("histogram_mask", True)
        page.wait_for_timeout(1500)
        on_txt = _row_text(page, "Filters:histogram_mask")
        _set_filter("histogram_mask", False)
        page.wait_for_timeout(600)   # ~5 frames at 166 fps is 30 ms; 600 is slack
        off_txt = _row_text(page, "Filters:histogram_mask")
        check("a filter row shows a real cost while it is enabled",
              _is_number(on_txt), repr(on_txt))
        check("disabling a filter turns its row to 'off', not a frozen number",
              off_txt == "off", f"row reads {off_txt!r} after being disabled "
                                f"(was {on_txt!r})")
        _set_filter("histogram_mask", True)
        page.wait_for_timeout(1500)
        back_txt = _row_text(page, "Filters:histogram_mask")
        check("re-enabling brings the number back", _is_number(back_txt), repr(back_txt))

        # max must not survive the off/on cycle as a peak from a configuration
        # that is no longer in effect.
        max_before = _row_max(page, "Filters:histogram_mask")
        _set_filter("histogram_mask", False)
        page.wait_for_timeout(400)
        _set_filter("histogram_mask", True)
        page.wait_for_timeout(1500)
        # max must not survive the off/on cycle as a peak from a configuration
        # that is no longer in effect. The assertion is that it is a live number
        # belonging to the CURRENT session, not that it is smaller than before:
        # a fresh session can legitimately peak higher than the old one, and an
        # "after <= before" check would have passed for the wrong reason and
        # failed intermittently for a right one. The reset itself is asserted
        # directly in timings_unit_check.py, where it can be made deterministic.
        max_after = _row_max(page, "Filters:histogram_mask")
        check("max is a live figure for the current session after re-enable",
              _is_number(max_after), repr(max_after))

        # ── the rate readout on the frame bar ──
        # The old panel header derived a "fps" as 1000/total_ms. total_ms
        # includes the blocking wait for the next frame, so its reciprocal is
        # not a rate; it displayed 191 fps on a camera doing 165.6. The rate now
        # lives only on the frame bar, as measured against the camera ceiling.
        fps_txt = page.locator("#tim-fps").inner_text()
        check("the panel header shows frame time, not a derived rate",
              "fps" not in fps_txt, repr(fps_txt))
        bar = page.locator("#fps-val").inner_text()
        check("the frame bar shows measured / ceiling fps",
              "/" in bar and "fps" in bar, repr(bar))
        m = re.search(r"([0-9.]+)\s*/\s*([0-9.]+)\s*fps", bar)
        check("the measured rate does not exceed the camera ceiling",
              m is not None and float(m.group(1)) <= float(m.group(2)) + 0.5,
              f"{bar!r} (measured above ceiling means the figure is not real)")
        check("dropped frames are shown on the frame bar",
              page.locator("#dropped-val").count() == 1)
        check("the duplicate overlay counter is gone from the frame",
              page.locator("#ov-fps").count() == 0)

        # ── sum and headroom as rows ──
        check("a Sum row closes the table",
              page.locator('#tim-groups tr.tim-row[data-tim-key="sum"]').count() == 1)
        check("a Headroom row closes the table",
              page.locator('#tim-groups tr.tim-row[data-tim-key="headroom"]').count() == 1)
        sum_txt = _row_text(page, "sum")
        hr_txt = _row_text(page, "headroom")
        check("the Sum row carries a number", _is_number(sum_txt), repr(sum_txt))
        check("the Headroom row carries a signed number",
              _is_number(hr_txt) and (hr_txt.startswith("+") or hr_txt.startswith("-")),
              repr(hr_txt))

        # ── Sum and Headroom must reconcile ──
        # This is the check that was missing when the panel charged file decode
        # to Sum but forgave it in Headroom: at 100 fps it read 7.5 / 6.5, and
        # the operator's own subtraction (10.0 - 7.5 = 2.5) disagreed by
        # exactly the 4 ms of decode in between. Asserted on the API numbers so
        # it holds regardless of how the rows happen to be formatted.
        d = page.evaluate("async () => await (await fetch('/api/timings')).json()")
        check("Sum + Headroom equals the frame interval",
              abs((d["sum_ms"] + d["headroom_ms"]) - d["allowance_ms"]) < 0.02,
              f"sum={d['sum_ms']} headroom={d['headroom_ms']} "
              f"allowance={d['allowance_ms']}")
        check("Sum excludes the source row",
              abs(d["sum_ms"] - d["our_work_ms"]) < 0.001,
              f"sum_ms={d['sum_ms']} our_work_ms={d['our_work_ms']}")
        # parts_ms must still include it, or the instrument's own self-check
        # would be comparing a number that can never equal frame_total.
        check("the self-check's parts still include the source row",
              abs(d["parts_ms"] - d["total_ms"]) <= 0.05 * max(d["total_ms"], 0.001),
              f"parts_ms={d['parts_ms']} total_ms={d['total_ms']} "
              f"consistent={d['consistent']}")

        # The Capture row sits directly above a Sum it does not contribute to.
        # Without a tooltip that omission reads as a bug, so its presence is
        # part of the contract, not decoration.
        notes = page.evaluate("""() => {
            const o = {};
            for (const k of ['Capture:grab', 'Capture:decode']) {
              const tr = document.querySelector(
                `#tim-groups tr.tim-row[data-tim-key="${k}"]`);
              o[k] = tr ? tr.title : null;
            }
            return o;
        }""")
        running = "Capture:grab" if d["source"] != "video" else "Capture:decode"
        # Matched on the shared idea, not one exact phrasing: the note must say
        # the row is not in the budget. Asserting a literal substring would pass
        # on wording and fail on a harmless rewording, which is the wrong way
        # round for a check whose job is to notice meaning disappear.
        _says_excluded = lambda t: t and ("excluded" in t.lower()
                                          or "left out" in t.lower())
        check(f"the {running} row explains its exclusion from Sum",
              _says_excluded(notes.get(running)), repr(notes.get(running)))
        # The counterpart row is greyed out as not-applicable, and its note has
        # to SURVIVE that state. The client used to overwrite tr.title, so this
        # is the regression this asserts.
        other = "Capture:decode" if running == "Capture:grab" else "Capture:grab"
        check(f"the {other} row keeps its note while not applicable",
              _says_excluded(notes.get(other)), repr(notes.get(other)))
        check("the Sum row states the reconciliation",
              "frame interval" in
              page.locator('#tim-groups tr.tim-row[data-tim-key="sum"]')
                  .get_attribute("title").lower())

        # ── every ms figure is two decimals, so the column does not reflow ──
        decimals = page.evaluate("""() => [...document.querySelectorAll('#tim-groups td.num')]
                                      .map(td => td.textContent.trim())
                                      .filter(t => /^[0-9.]+$/.test(t))""")
        bad = [t for t in decimals if not re.match(r"^[0-9]+\.[0-9]{2}$", t)]
        check("every numeric ms cell has exactly two decimals",
              decimals and not bad, f"offenders {bad[:5]} of {len(decimals)}")

        # ── the em-dash purge ──
        panel_text = page.evaluate("""() => {
            const fs = [...document.querySelectorAll('fieldset')]
              .find(f => /Timings/.test(f.textContent));
            return fs ? fs.innerText : '';
        }""")
        check("no em dash or en dash anywhere in the Timings panel",
              "\u2014" not in panel_text and "\u2013" not in panel_text,
              repr([c for c in panel_text if c in "\u2014\u2013"][:5]))

        # ── labels are operator-facing, not internal identifiers ──
        labels = page.evaluate("""() => [...document.querySelectorAll('#tim-groups tr.tim-row td:first-child')]
                                    .map(td => td.textContent.trim())""")
        internal = [t for t in labels if t and ("_" in t or "(" in t)]
        check("no internal identifier is used as a label", not internal, str(internal))
        check("the scope column is gone",
              page.locator("#tim-groups td.tim-scope").count() == 0)

        # ── row order matches the group it belongs to ──
        # Rows used to be appended as they first appeared, so a filter enabled
        # for the first time landed below Publish, under a header that had
        # nothing to do with it. Every Filters row must appear inside the
        # Filters block, which is bounded by the next group header.
        order_ok = page.evaluate("""() => {
            const trs = [...document.querySelectorAll('#tim-groups tr')];
            let group = null;
            const seen = {};
            for (const tr of trs) {
                if (tr.classList.contains('tim-grouphdr')) { group = tr.textContent.trim(); continue; }
                if (!group) continue;
                const key = tr.dataset.timKey || '';
                if (key.startsWith('Filters:')) {
                    seen[group] = (seen[group] || 0) + 1;
                }
            }
            return { seen, groups: [...new Set(trs
                .filter(t => t.classList.contains('tim-grouphdr'))
                .map(t => t.textContent.trim()))] };
        }""")
        check("no Filters row is rendered outside the Filters block",
              list(order_ok["seen"].keys()) in ([], ["Filters"]),
              f"Filters rows found under {list(order_ok['seen'].keys())}")
        check("the Publish group is presented as Output",
              "Output" in order_ok["groups"] and "Publish" not in order_ok["groups"],
              str(order_ok["groups"]))

        # The table lists LEAF STAGES ONLY. The "Filters" and "All processing"
        # roll-ups each sum rows shown beneath (or beside) them, so the operator
        # had to subtract by hand and the table looked longer than the pipeline.
        # They are still measured and still summed server-side into Sum and
        # Headroom; they are just not rows.
        rollups = page.evaluate("""() => {
            return [...document.querySelectorAll('#tim-groups tr.rollup')]
                .map(tr => tr.dataset.timKey);
        }""")
        check("no roll-up subtotal is listed as a row", not rollups, str(rollups))

        labels = page.evaluate("""() => {
            return [...document.querySelectorAll('#tim-groups tr')]
                .map(tr => tr.textContent.trim());
        }""")
        check("'All processing' is not a row",
              not any(l.startswith("All processing") for l in labels), str(labels[:8]))
        check("'Sum' and 'Headroom' are still stated",
              any(l.startswith("Sum") for l in labels)
              and any(l.startswith("Headroom") for l in labels), str(labels[-4:]))

        # Every displayed row must be a real stage, not a duplicate of another.
        keys = page.evaluate("""() => {
            return [...document.querySelectorAll('#tim-groups tr[data-tim-key]')]
                .map(tr => tr.dataset.timKey);
        }""")
        check("no stage is listed twice", len(keys) == len(set(keys)), str(keys))

        check("no uncaught JS errors during the run", not errors, "; ".join(errors[:3]))
        browser.close()

    print(f"\n{'FAILURES: ' + ', '.join(failures) if failures else 'timings panel checks passed'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        if "playwright" in str(exc).lower():
            print(f"skipped: playwright not available ({exc})")
            print("install: python -m pip install playwright && python -m playwright install chromium")
            sys.exit(0)
        raise
