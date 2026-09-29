# Testing

## Running

Most suites are standalone and take an optional base URL:

```bash
python3 tools/smoke_test.py                              # defaults to http://localhost:8765
python3 tools/phase25_edgepair_count_check.py http://localhost:8765
```

The server must be running, and **must be restarted after any `app/**.py`
change** — a stale process will silently test the old code.

`tools/gen_test_clip.py` regenerates `assets/test_clip.avi`, the synthetic
clip used when no camera is present.

## Suites

`tools/phase*.py`, one per feature area. Naming is chronological rather than
thematic; the most recent additions cover edge-pair droplet detection
(`phase25`), wall geometry (`phase11`) and the mini console (`phase24b`).

## What the browser suites can and can't check

**Test real clicks, not synthetic ones.** `element.click()` from `page.evaluate()`
calls the handler directly and never runs hit-testing, so it passes on an
element that a user could not possibly click. To check a control is actually
reachable, use a real mouse click, or assert with `document.elementFromPoint()`
at the control's centre and check what comes back.

**Animation can't be verified by a screenshot.** A single capture catches
neither intermediate frames nor easing. Where motion matters, sample values
over time (requestAnimationFrame) and compare the numbers — e.g. that a closing
animation at time *t* matches the opening at *T - t* — and treat screenshots as
a sanity check only.
