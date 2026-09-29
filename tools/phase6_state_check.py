#!/usr/bin/env python3
"""P6 validation: filter/histogram single source of truth, and honest source state.

Behavioral, not source-grep. Two confirmed data bugs are covered:

  1. The histogram pane and the filter cards both edit histogram_mask / log_transform /
     frame_diff. They used to drift: the pane showed Min 0/Max 255 with mask+log off
     while the cards showed the mask ON at a different range.
  2. video_* / fps* persisted across a source change, so the UI kept showing the old
     video's frame rate and position after switching back to the live camera.

Runs under system python3 (Playwright is a testing tool, never a project dependency).
Exits non-zero if any assertion fails.
"""
import json
import sys
import time
import urllib.error
import urllib.request

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
MIRRORED = ("histogram_mask", "log_transform", "frame_diff")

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


def truth():
    return {f["name"]: f for f in api("GET", "/api/filters")["filters"]}


def put(name, enabled, params=None):
    api("POST", "/api/filters/set",
        {"name": name, "enabled": enabled, "params": params or {}})


def check_source_transitions():
    api("POST", "/api/camera/start?filepath=recordings/test.mkv")
    time.sleep(2.0)
    vid = api("GET", "/api/state")
    check("video source live", vid["source"]["type"] == "video", str(vid["source"]))
    check("video reports a frame rate", vid["fps"] > 0, f"fps={vid['fps']}")
    check("video reports a frame position", vid["source"]["frame"] > 0,
          f"frame={vid['source']['frame']}")

    api("POST", "/api/camera/live")
    time.sleep(2.0)
    live = api("GET", "/api/state")
    src = live["source"]
    check("live source type", src["type"] == "live", str(src))
    check("live clears video frame", src["frame"] == 0, f"frame={src['frame']}")
    check("live clears total frames", src["total_frames"] == 0, f"total={src['total_frames']}")
    check("live clears video duration", src["duration"] == 0, f"duration={src['duration']}")
    check("live clears paused flag", src["video_paused"] is False, str(src))
    check("live reports no frame rate", live["fps"] == 0, f"fps={live['fps']}")
    check("live reports no measured fps", live["fps_measured"] == 0,
          f"fps_measured={live['fps_measured']}")

def check_pane_mirrors(backend):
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
        page.wait_for_selector('.mini-tab[data-pane="filters"]', timeout=10000)

        # The sync runs when the Filters pane is populated; the pane is hidden
        # until activated, so activate it before waiting on its inputs.
        page.click('.mini-tab[data-pane="filters"]')
        page.wait_for_selector('.filter-card[data-name="histogram_mask"] [data-p="hist_min"]', state="visible", timeout=10000)
        page.wait_for_timeout(1200)

        # P24: every one of these used to be a standalone input with a fixed id
        # (hist-min, hist-log, fd-enable, ...). They are now ordinary parameters
        # on their filter cards, so they are read by data attributes instead. The
        # assertion is unchanged in meaning: the UI must show what the backend
        # actually has, not a value the UI invented.
        got = page.evaluate("""() => {
            const card = (n) => document.querySelector(
              `#filter-cards .filter-card[data-name="${n}"]`);
            const val = (n, p) => +card(n).querySelector(`[data-p="${p}"]`).value;
            const on = (n) => card(n).querySelector('.fc-enable').checked;
            return {
                min: val('histogram_mask', 'hist_min'),
                max: val('histogram_mask', 'hist_max'),
                mask: on('histogram_mask'),
                log: on('log_transform'),
                fd: on('frame_diff'),
                delta: val('frame_diff', 'delta'),
                thresh: val('frame_diff', 'threshold'),
            };
        }""")
        hm = backend["histogram_mask"]["params"]
        fd = backend["frame_diff"]["params"]
        check("histogram min mirrors backend", got["min"] == hm["hist_min"],
              f'{got["min"]} vs {hm["hist_min"]}')
        check("histogram max mirrors backend", got["max"] == hm["hist_max"],
              f'{got["max"]} vs {hm["hist_max"]}')
        check("mask checkbox mirrors backend",
              got["mask"] is backend["histogram_mask"]["enabled"], str(got["mask"]))
        check("log checkbox mirrors backend",
              got["log"] is backend["log_transform"]["enabled"], str(got["log"]))
        check("frame-diff checkbox mirrors backend",
              got["fd"] is backend["frame_diff"]["enabled"], str(got["fd"]))
        check("frame-diff delta mirrors backend", got["delta"] == fd["delta"],
              f'{got["delta"]} vs {fd["delta"]}')
        check("frame-diff threshold mirrors backend", got["thresh"] == fd["threshold"],
              f'{got["thresh"]} vs {fd["threshold"]}')

        # The filter cards must agree with the pane, not merely with the backend.
        cards = page.evaluate("""() => {
            const out = {};
            document.querySelectorAll(".filter-card").forEach(c => {
                const name = c.querySelector("strong")?.textContent?.trim();
                const en = c.querySelector(".fc-enable")?.checked;
                if (name) out[name] = en;
            });
            return out;
        }""")
        check("filter card agrees on mask", cards.get("Histogram Mask") is True,
              str(cards.get("Histogram Mask")))
        check("filter card agrees on log", cards.get("Log Transform") is True,
              str(cards.get("Log Transform")))
        check("no page errors", not errors, "; ".join(errors[:3]))
        browser.close()


def main():
    # Deliberately non-default state so a stale pane cannot accidentally agree.
    put("histogram_mask", True, {"hist_min": 61, "hist_max": 159})
    put("log_transform", True)
    put("frame_diff", True, {"delta": 7, "threshold": 44})
    backend = truth()
    check("backend has the set state",
          backend["histogram_mask"]["params"]["hist_min"] == 61
          and backend["log_transform"]["enabled"] is True,
          json.dumps({k: backend[k]["enabled"] for k in MIRRORED}))

    check_source_transitions()
    check_pane_mirrors(backend)

    print(f"\n{_checks - len(_failed)}/{_checks} passed")
    if _failed:
        print("failed: " + ", ".join(_failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
