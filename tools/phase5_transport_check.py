#!/usr/bin/env python3
"""P5 contract: video transport must not lie about a paused source, and the
Camera pane must expose real transport controls driven by the source state.

Every assertion here is a regression that was actually observed:
  * a paused video was replaced by the NO CAMERA SIGNAL placeholder
  * pause/restart/return-to-camera had working endpoints but no UI
  * the transport buttons were text labels rather than stateful SVG icons
"""
from __future__ import annotations
import re, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAIN = (ROOT / "app/main.py").read_text()
HTML = (ROOT / "static/index.html").read_text()
JS = (ROOT / "static/app.js").read_text()
CSS = (ROOT / "static/style.css").read_text()
CAMERA_PANE = re.search(
    r'<div class="mini-pane active" data-pane="camera">(.*?)</div>\s*\n\s*<div class="mini-pane" data-pane="filters"',
    HTML, re.S)

failures: list[str] = []
checks = 0


def check(name: str, cond: bool, info: str = "") -> None:
    global checks
    checks += 1
    if not cond:
        failures.append(f"{name} {info}".strip())
        print(f"FAIL: {name} {info}".strip())
    else:
        print(f"ok: {name}")


def body_of(source: str, header: str) -> str:
    """Return a function body without a brace-scanner that trips on dict literals."""
    start = source.index(header)
    rest = source[start:]
    nxt = re.search(r"\n(?=@app\.|def |class |async def )", rest)
    return rest[: nxt.start()] if nxt else rest


print("--- backend: a paused video is a live stream, not a missing one ---")
gen = body_of(MAIN, "    async def _gen():")
# The paused/dead decision is made by the _source_is_idle closure, which is
# defined *before* _gen and referenced inside it. Scan the whole stream_mjpeg
# body so the check sees both the helper and its call site.
stream = body_of(MAIN, 'async def stream_mjpeg()')
check("stream consults video_paused", "video_paused" in stream,
      "the generator must know the difference between paused and dead")
check("paused path re-sends the retained frame",
      "state_lock" in gen and ("jpg = retained[0]" in gen or "jpg = last_sent" in gen),
      "on timeout while paused it must re-send the last good JPEG")
check("no-signal only when genuinely unavailable",
      "source_type" in gen or "unavailable" in stream,
      "the placeholder must be reserved for a stopped/unavailable source")
check("stream still unregisters its consumer", "unregister_frame_consumer" in gen)

print("--- backend: transport endpoints exist and are honest ---")
for route, method in (("/api/video/pause", "post"), ("/api/video/resume", "post"),
                      ("/api/video/restart", "post"), ("/api/camera/live", "post"),
                      ("/api/recordings", "get")):
    check(f"endpoint {route}", f'@app.{method}("{route}")' in MAIN)
check("pause rejects a non-video source", "409" in body_of(MAIN, "async def video_pause()"))
check("recordings stay confined to recordings/", "relative_to" in body_of(MAIN, "async def list_recordings()"))

print("--- frontend: transport UI lives in the camera pane ---")
check("camera pane exists", CAMERA_PANE is not None)
pane = CAMERA_PANE.group(1) if CAMERA_PANE else ""
for control in ("video-select", "btn-load-video", "btn-video-toggle",
                "btn-video-restart", "btn-camera-live", "transport-status"):
    check(f"camera pane has #{control}", f'id="{control}"' in pane)
check("transport is not left in the config tab", 'id="cfg-video-select"' not in HTML,
      "the load control must not live in two places")

print("--- frontend: SVG symbols, not text labels ---")
for symbol in ("icon-play", "icon-pause", "icon-restart", "icon-camera"):
    check(f"svg symbol {symbol}", f'id="{symbol}"' in HTML)
check("sprite is aria-hidden", 'class="svg-sprite"' in HTML and 'aria-hidden="true"' in HTML)
toggle = re.search(r'id="btn-video-toggle"(.*?)</button>', pane, re.S)
check("toggle button hosts <use>, not a text label",
      toggle is not None and "<use" in toggle.group(1),
      "the transport button must render an icon, not the word Pause")

print("--- frontend: the button reflects real source state ---")
check("state drives the transport icon", "video_paused" in JS,
      "the UI must read video_paused from the state payload")
check("paused state swaps play/pause", "icon-play" in JS and "icon-pause" in JS)
check("disabled when no video source", "disabled" in JS)
check("pause calls the backend", "/api/video/pause" in JS)
check("resume calls the backend", "/api/video/resume" in JS)
check("restart calls the backend", "/api/video/restart" in JS)
check("return-to-camera calls the backend", "/api/camera/live" in JS)
check("transport status is surfaced", "transport-status" in JS)
check("no stale text-only transport labels", "btn-video-toggle" in JS and "Pause</button>" not in pane)

print("--- styling: icons must be sized and inherit colour ---")
check("svg sprite hidden from layout", "svg-sprite" in CSS)
check("transport button styles exist", "transport" in CSS or "btn-icon" in CSS)
check("icon buttons are square-ish", "aspect-ratio" in CSS or "width" in CSS)

print()
if failures:
    print(f"{len(failures)} of {checks} P5 transport checks FAILED:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print(f"all P5 transport checks passed ({checks}/{checks})")
