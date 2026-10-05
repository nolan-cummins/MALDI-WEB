#!/usr/bin/env python3
"""Array tracker velocity, offline.

Droplets of a known speed are rendered (anti-aliased, with sensor noise) at
several frame rates and measured. The estimator under test follows each edge
over many frames; the old frame-to-frame method, re-implemented here as the
baseline, is shown beside it. It differenced consecutive frames, kept only the
forward steps, and divided by the time the tracker thread happened to get to
each frame (a 2 ms poll), so its error exploded as the frame rate went up.

Run: python tools/velocity_check.py
"""
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.trackers import ChannelTracker, LineGate, TrackerEngine, _edge_pairs
from app import state as appstate

fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f"  {info}"))
    if not cond:
        fails.append(name)


L, W, DW = 400, 30, 30.0           # channel length / width, droplet width (px)


def make(partial=False):
    return ChannelTracker(
        name="A", type="array", enabled=True, allow_partial=partial,
        start_gate=LineGate(point_a=(5.0, 5.0), point_b=(5.0, 24.0), name="Start"),
        end_gate=LineGate(point_a=(394.0, 5.0), point_b=(394.0, 24.0), name="End"),
        threshold=128)


def render(lefts, rng, noise=3.0, width=DW):
    """Channel strip with droplets whose left edges are at `lefts` (sub-pixel)."""
    cols = np.arange(L)
    cov = np.zeros(L)
    for xl in lefts:
        cov += np.clip(np.minimum(cols + 1, xl + width) - np.maximum(cols, xl), 0, 1)
    img = np.full((W, L), 200.0)
    img[5:25, :] = 200 - 170 * np.clip(cov, 0, 1)
    img += rng.normal(0, noise, img.shape)
    return np.clip(img, 0, 255).astype(np.uint8)


def run(v, fps, *, proc_jitter=0.002, cap_jitter=1e-4, seconds=2.0, seed=0, drop=0.0,
        partial=False, width=DW, droplets=3, spacing=130.0, tracker=None):
    """Return (new estimate, old-method estimate) for a true speed `v` px/s.

    `proc_jitter` is the spread of the time each frame reaches the tracker (what
    the old code stamped frames with); `cap_jitter` is the grab-time jitter that
    the new code is handed. `drop` is the fraction of frames the tracker never
    sees (the pool is drop-oldest), whose stamps then skip.
    """
    rng = np.random.default_rng(seed)
    t = tracker or make(partial)
    old, prev, prev_t = [], None, None
    for k in range(int(seconds * fps)):
        tt = k / fps
        if drop and rng.random() < drop:
            continue
        lefts = [60 - width + v * tt - i * spacing for i in range(droplets)]
        img = render(lefts, rng, width=width)
        t.evaluate(img, frame_idx=k, timestamp=tt + rng.normal(0, cap_jitter))
        t_old = tt + rng.uniform(0, proc_jitter)
        prof = np.array(t._raw_profile)
        pairs = _edge_pairs(prof, 128, False, len(prof))
        if prev is not None:
            used = set()
            for p in pairs:
                for i, b in enumerate(prev):
                    if i in used:
                        continue
                    if min(p["rise"], b["rise"]) - max(p["fall"], b["fall"]) > 0:
                        used.add(i)
                        adv = (p["fall"] + p["rise"]) / 2 - (b["fall"] + b["rise"]) / 2
                        if adv > 0 and t_old > prev_t:
                            old.append(adv / (t_old - prev_t))
                        break
        prev, prev_t = pairs, t_old
    new = t.run_stats(seconds)["avg_velocity_px_s"]
    return new, (float(np.mean(old)) if old else None), t


def pct(x, v):
    return "none" if x is None else f"{x:9.1f} ({100 * (x - v) / v:+6.1f}%)"


# ── 1. accuracy across frame rates and speeds ───────────────────────────────
print("true speed vs measured (new | old frame-to-frame method)")
worst_new, old_beats_new = 0.0, []
for fps in (100, 250, 500, 1000):
    for v in (50.0, 400.0, 3000.0):
        if v / fps > 1.5 * DW:           # further than a droplet and a half per frame
            continue
        new, old, _ = run(v, fps)
        print(f"  fps={fps:5d} v={v:7.1f}   new {pct(new, v)}   old {pct(old, v)}")
        err = abs(new - v) / v if new else 1.0
        worst_new = max(worst_new, err)
        if fps >= 500 and old and abs(old - v) / v < err:
            old_beats_new.append((fps, v))
check("every speed within 5% of true at every frame rate", worst_new < 0.05, f"worst {worst_new:.3f}")
check("at high frame rates the old method was never better", not old_beats_new, old_beats_new)

# ── 2. a droplet that moves further than its own width per frame ────────────
new, _, _ = run(3000.0, 100)                      # 30 px/frame, droplet 30 px wide
check("a droplet faster than its width per frame is still followed",
      new is not None and abs(new - 3000) / 3000 < 0.05, new)

# ── 3. the stamps the tracker is handed, not when it ran ────────────────────
# Same frames, same capture stamps; only the processing jitter differs, and the
# new code never sees it.
a, _, _ = run(400.0, 500, proc_jitter=0.0)
b, _, _ = run(400.0, 500, proc_jitter=0.004)
check("processing-time jitter does not touch the result", a == b, (a, b))

# ── 4. capture jitter and skipped frames ────────────────────────────────────
new, _, _ = run(400.0, 500, cap_jitter=3e-4)
check("0.3 ms of capture-time jitter at 500 fps stays within 5%",
      new is not None and abs(new - 400) / 400 < 0.05, new)
new, _, _ = run(400.0, 500, drop=0.3, seed=3)
check("30% of frames dropped (their stamps skip) stays within 5%",
      new is not None and abs(new - 400) / 400 < 0.05, new)

# ── 5. nothing moving, or moving backwards, is not a velocity ───────────────
new, _, t = run(0.0, 500, seconds=1.0)
# Positive-only means the noise floor reads slightly above zero rather than
# averaging out; with a fit over many frames it is a few px/s at 500 fps.
check("stationary droplets read ~0 (noise floor < 10 px/s)", new is None or new < 10, new)
new, _, t = run(-400.0, 500, seconds=0.5, droplets=1)
check("flow against start -> end is not reported", new is None, new)

# ── 6. partial mode: a plug longer than the array has one edge in view ──────
t = make(partial=True)
rng = np.random.default_rng(1)
for k in range(400):
    tt = k / 500.0
    img = render([-600 + 400.0 * tt], rng, width=900.0)        # trailing edge crosses the array
    t.evaluate(img, frame_idx=k, timestamp=tt)
s = t.run_stats(0.8)["avg_velocity_px_s"]
check("partial mode: single-edge velocity ~400 px/s", s is not None and abs(s - 400) / 400 < 0.05, s)

# ── 7. reset starts a new run ───────────────────────────────────────────────
_, _, t = run(400.0, 500, seconds=0.5)
check("a run has a velocity", t.telemetry()["avg_speed_px_s"] is not None)
t.reset_state()
check("reset clears it", t.telemetry()["avg_speed_px_s"] is None and t.run_stats(1)["avg_velocity_px_s"] is None)

# ── 8. frames are stamped when they are grabbed ─────────────────────────────
n0 = appstate.next_source_frame_n()
before = time.perf_counter()
n1 = appstate.next_source_frame_n()
after = time.perf_counter()
ts = appstate.frame_capture_time(n1)
check("frame_capture_time is the moment of the grab", ts is not None and before <= ts <= after, ts)
check("frame_capture_time knows the previous frame too", appstate.frame_capture_time(n0) is not None)
check("an unknown frame has no time", appstate.frame_capture_time(None) is None
      and appstate.frame_capture_time(n1 + 10_000) is None)
for _ in range(appstate._CAPTURE_TIMES_KEPT + 5):
    appstate.next_source_frame_n()
check("old stamps age out, so the table stays bounded",
      appstate.frame_capture_time(n0) is None
      and len(appstate._capture_times) <= appstate._CAPTURE_TIMES_KEPT + 1, len(appstate._capture_times))

# ── 9. the engine passes the capture stamp down ─────────────────────────────
eng = TrackerEngine()
eng.add_tracker(make())
rng = np.random.default_rng(2)
for k in range(30):
    eng.process(render([40 + 0.8 * k], rng), timestamp=1000.0 + k / 500.0, frame_idx=k)
tr = eng.get_tracker("A")
check("process() uses the stamp it is given, not the wall clock",
      tr._run_t0 == 1000.0 and abs(tr._run_t_last - (1000.0 + 29 / 500.0)) < 1e-9, (tr._run_t0, tr._run_t_last))

print()
print("FAILED: " + ", ".join(fails) if fails else "all velocity checks passed")
sys.exit(1 if fails else 0)
