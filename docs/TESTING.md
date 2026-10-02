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
thematic. `phase7h` (recording semantics), `phase7i` (spool framing and overlay)
and `phase21` (recording pipeline) are the ones that matter after a change to
the recording path.

## Recording and performance checks

These are standalone and need no server except where noted.

```bash
python3 tools/ram_spool_check.py       # the in-RAM ring: order, bounds, no-block
python3 tools/_revert_get.py           # proves that check catches the bug it guards
python3 tools/codec_bench.py           # which lossless codec sustains 434 fps
python3 tools/overlay_prof.py          # where _compose_processed_bgr spends its time
python3 tools/disk_bench.py            # sustained NVMe write/read past SLC cache
python3 tools/grab_real_frames.py 700  # real camera frames, for the benchmarks above
python3 tools/verify_session.py DIR    # offline check of a recorded session
```

**`codec_bench.py` needs real frames, not synthetic ones.** `nullsrc` is a
constant pattern that compresses for free and reported 620 fps for FFV1; uniform
noise is the incompressible worst case and reported 214. Real frames sit at a
zlib ratio of 0.471 and FFV1 does 452–487. Those three numbers bracket the
truth widely enough to produce opposite conclusions, so benchmark against
`real_frames.npy`.

**`grab_real_frames.py` requires the server to be stopped** — the camera admits
one client. It walks the exposure down until the frame stops being saturated; a
blown-out frame compresses to 0.004 and would flatter every option.

**`tools/_revert_get.py` exists because a test that passes on the fix but would
also pass on the bug is not a test.** It restores the bug, runs the check,
expects failure, and puts the fix back.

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
