#!/usr/bin/env python3
"""One-Offs: Spontaneous Characterization, offline.

No server. Locks down the sampling (exactly N points, every one inside the
corridor, one per stratum, reproducible from the seed), the config round-trip
that resume depends on, the runner's done/stop bookkeeping, and the tracker
run statistics and inverted-polarity fixes the program relies on.
"""
import asyncio
import json
import math
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.oneoffs import lhs_spontaneous as lhs
from app.trackers import ChannelTracker, LineGate, _detect_walls

fails = []


def check(name, cond, info=""):
    print(("ok: " if cond else "FAIL: ") + name + ("" if cond else f" {info}"))
    if not cond:
        fails.append(name)


ROWS = [{"P_w": 120, "P_o_low": 90, "P_o_high": 160},
        {"P_w": 1000, "P_o_low": 700, "P_o_high": 1050},
        {"P_w": 400, "P_o_low": 300, "P_o_high": 470},
        {"P_w": 700, "P_o_low": 520, "P_o_high": 760}]

def edge_dist(p, poly):
    """Distance from p to the corridor outline."""
    poly = np.asarray(poly, float)
    best = np.inf
    for a, b in zip(poly, np.roll(poly, -1, axis=0)):
        t = np.clip(np.dot(p - a, b - a) / max(np.dot(b - a, b - a), 1e-12), 0, 1)
        best = min(best, float(np.hypot(*(p - (a + t * (b - a))))))
    return best


def inside_or_on(p, poly, tol=0.011):
    """Points are rounded to 0.01 mBar, so one on the outline may sit a hair
    either side of it; ray casting alone is not reliable there."""
    return lhs.point_in_polygon(p, poly) or edge_dist(p, poly) <= tol


# ── sampling ──
g = lhs.generate(ROWS, 1000, seed=7, design="lhs")
pts = np.array(g["points"])
check("exactly N points", len(pts) == 1000, len(pts))
check("8 vertices", len(g["polygon"]) == 8)
check("polygon is lower ascending then upper descending",
      [p[0] for p in g["polygon"]] == [120, 400, 700, 1000, 1000, 700, 400, 120])
inside = [lhs.point_in_polygon(p, g["polygon"]) for p in pts]
check("every point inside the corridor", all(inside), f"{inside.count(False)} outside")
check("same seed, same points", lhs.generate(ROWS, 1000, seed=7, design="lhs")["points"] == g["points"])
check("different seed, different points", lhs.generate(ROWS, 1000, seed=8, design="lhs")["points"] != g["points"])
check("random seed is reported", isinstance(lhs.generate(ROWS, 10)["seed"], int))

# Stratification: invert the mapping and confirm one point per stratum in u, v.
pw, lo, hi = (np.array([r[k] for r in sorted(ROWS, key=lambda r: r["P_w"])])
              for k in ("P_w", "P_o_low", "P_o_high"))
grid = np.linspace(pw[0], pw[-1], 8193)
width = np.interp(grid, pw, hi) - np.interp(grid, pw, lo)
area = np.concatenate(([0.0], np.cumsum((width[1:] + width[:-1]) / 2 * np.diff(grid))))
area /= area[-1]
u = np.interp(pts[:, 0], grid, area)
lo_at, hi_at = np.interp(pts[:, 0], pw, lo), np.interp(pts[:, 0], pw, hi)
v = (pts[:, 1] - lo_at) / (hi_at - lo_at)
# Points are rounded to 0.01 mBar, so a point may land a hair over its stratum
# boundary; allow a handful of neighbours swapping, never a systematic gap.
u_strata = np.bincount(np.clip((u * 1000).astype(int), 0, 999), minlength=1000)
v_strata = np.bincount(np.clip((v * 1000).astype(int), 0, 999), minlength=1000)
check("u stratified (~one per stratum)", (u_strata == 0).sum() <= 10, (u_strata == 0).sum())
check("v stratified (~one per stratum)", (v_strata == 0).sum() <= 10, (v_strata == 0).sum())

# Area-uniform: the left and right halves of the corridor area get ~half each.
check("density uniform over area", abs((u < 0.5).mean() - 0.5) < 0.01, (u < 0.5).mean())
nn = g["nn_mean_mbar"]
check("coverage reports min spacing and largest gap",
      g["nn_min_mbar"] is not None and g["gap_max_mbar"] is not None, g)
expected = 0.5 / np.sqrt(1000 / (area_total := np.trapezoid(width, grid)
                                 if hasattr(np, "trapezoid") else np.trapz(width, grid)))
check("NN distance reported and plausible", nn and 0.6 * expected < nn < 1.6 * expected,
      f"{nn} vs ~{expected:.2f}")
print(f"   area {area_total:.0f} mBar^2, mean NN {nn} mBar")

# ── CVT (the default) ──
c = lhs.generate(ROWS, 1000, seed=7)
cpts = np.array(c["points"])
check("CVT is the default design", c["design"] == "cvt", c["design"])
check("CVT: exactly N points", len(cpts) == 1000, len(cpts))
check("CVT: every point inside the corridor or on its outline",
      all(inside_or_on(p, c["polygon"]) for p in cpts))
check("CVT: same seed, same points", lhs.generate(ROWS, 1000, seed=7)["points"] == c["points"])
check("CVT: no clumps (min spacing > half the mean)",
      c["nn_min_mbar"] > 0.5 * c["nn_mean_mbar"], c)
check("CVT: largest gap well under the LHS's", c["gap_max_mbar"] < 0.6 * g["gap_max_mbar"],
      (c["gap_max_mbar"], g["gap_max_mbar"]))
print(f"   LHS  spacing min {g['nn_min_mbar']} mean {g['nn_mean_mbar']} gap {g['gap_max_mbar']}")
print(f"   CVT  spacing min {c['nn_min_mbar']} mean {c['nn_mean_mbar']} gap {c['gap_max_mbar']}")
order_w = np.corrcoef(np.arange(len(cpts)), cpts[:, 0])[0, 1]
check("CVT: run order is shuffled, not swept", abs(order_w) < 0.15, order_w)
# ── CVT with the boundary (the default) vs without ──
on_edge = np.array([edge_dist(p, c["polygon"]) <= 0.011 for p in cpts])
check("CVT includes the boundary by default", c["boundary"] is True, c.get("boundary"))
check("CVT boundary: every vertex is a design point",
      all(np.hypot(*(cpts - v).T).min() <= 0.011 for v in np.array(c["polygon"])))
check("CVT boundary: a row of points along the outline", 0.05 < on_edge.mean() < 0.3, on_edge.mean())
cb = lhs.generate(ROWS, 1000, seed=7, boundary=False)
cbp = np.array(cb["points"])
check("CVT without boundary: no point on the outline, all strictly inside",
      cb["boundary"] is False and all(lhs.point_in_polygon(p, cb["polygon"]) for p in cbp)
      and min(edge_dist(p, cb["polygon"]) for p in cbp) > 0.2 * cb["nn_mean_mbar"])
check("CVT boundary: no larger gap than without", c["gap_max_mbar"] <= cb["gap_max_mbar"] * 1.05,
      (c["gap_max_mbar"], cb["gap_max_mbar"]))
print(f"   CVT without boundary: spacing min {cb['nn_min_mbar']} mean {cb['nn_mean_mbar']} "
      f"gap {cb['gap_max_mbar']}")
tiny = lhs.generate(ROWS, 5, seed=7)
check("CVT boundary: too few points for an interior falls back to plain CVT",
      tiny["boundary"] is False and len(tiny["points"]) == 5, tiny.get("boundary"))
try:
    lhs.generate(ROWS, lhs.CVT_MAX_POINTS + 1, seed=1)
    check("CVT: N above its cap is refused", False)
except lhs.LhsError:
    check("CVT: N above its cap is refused", True)

for bad, why in [(ROWS[:3], "3 rows"),
                 ([dict(ROWS[0], P_o_low=200)] + ROWS[1:], "low >= high"),
                 ([dict(ROWS[0], P_w=400)] + ROWS[1:], "duplicate P_w"),
                 ([dict(ROWS[0], P_w="x")] + ROWS[1:], "non-numeric")]:
    try:
        lhs.generate(bad, 10, seed=1)
        check(f"rejects {why}", False)
    except lhs.LhsError:
        check(f"rejects {why}", True)

# ── config round-trip and runner ──
class FakeTracker:
    def __init__(self): self.resets = 0
    def stats(self, d): return {"droplet_count": 5, "avg_size_px": 12.0,
                                "avg_velocity_px_s": 300.0, "frequency_hz": 5 / d,
                                "arrivals": 5, "avg_size_um": 6.0,
                                "avg_velocity_um_s": 150.0, "um_per_px": 0.5,
                                "magnification": "20x", "depth_um": 50.0,
                                "channel_width_um": 20.0, "flow_rate_um3_s": 150000.0,
                                "flow_rate_nl_min": 9.0}


def run_points(root, cfg, stop_after=None):
    calls = {"pressures": [], "recordings": 0, "stops": 0}
    runner = lhs.LhsRunner()

    async def start_rec(folder):
        folder.mkdir(parents=True)
        (folder / "raw.mkv").write_bytes(b"")
        calls["recordings"] += 1
        if stop_after is not None and calls["recordings"] > stop_after:
            asyncio.get_running_loop().call_later(0.01, runner._stop.set)
        return {"ok": True}

    async def stop_rec():
        calls["stops"] += 1
        return {"ok": True}

    hooks = lhs.RunnerHooks(
        set_pressures=lambda a, b: calls["pressures"].append((a, b)),
        read_pressures=lambda: (1.0, 2.0),
        reset_tracker=lambda: True,
        tracker_stats=FakeTracker().stats,
        start_recording=start_rec, stop_recording=stop_rec)

    async def main():
        runner.start(root, cfg, hooks)
        await runner._task
    asyncio.run(main())
    return runner, calls


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "run"
    root.mkdir()
    g5 = lhs.generate(ROWS, 5, seed=3, design="lhs")
    cfg = lhs.new_config(root, g5, water_channel=0, oil_channel=1,
                         record={"duration_s": 0.05, "settle_s": 0.0, "fps": 30},
                         tracker={"name": "A"})
    lhs.save_config(root, cfg)
    # Stop during the 3rd recording: 2 done, the 3rd stays pending.
    runner, calls = run_points(root, cfg, stop_after=2)
    check("stop mid-run leaves the interrupted point pending",
          [p["done"] for p in cfg["points"]] == [True, True, False, False, False],
          [p["done"] for p in cfg["points"]])
    check("stopped run finalised its recording", calls["recordings"] == calls["stops"] == 3, calls)
    check("phase stopped", runner.phase == "stopped", runner.phase)
    first = cfg["points"][0]
    res = json.loads((root / first["folder"] / "results.json").read_text())
    check("results.json fields", all(k in res for k in (
        "droplet_count", "arrivals", "avg_size_px", "avg_velocity_px_s", "frequency_hz")), res)
    check("results.json carries px, um, the um/px used and the flow", (
        res["avg_size_px"], res["avg_size_um"], res["avg_velocity_px_s"],
        res["avg_velocity_um_s"], res["um_per_px"], res["magnification"],
        res["depth_um"], res["flow_rate_nl_min"]) == (12.0, 6.0, 300.0, 150.0, 0.5, "20x", 50.0, 9.0), res)
    check("csv holds the um columns", "avg_velocity_um_s" in (root / "lhs_points.csv").read_text().splitlines()[0]
          and "flow_rate_nl_min" in (root / "lhs_points.csv").read_text().splitlines()[0])
    check("folder named Pw_Po_time", first["folder"].startswith(
        f"Pw{first['P_w']:.1f}_Po{first['P_o']:.1f}_"), first["folder"])
    check("pressures set per point", calls["pressures"][0] == (first["P_w"], first["P_o"]))
    # Resume from disk: only the 3 pending points are recorded.
    _, loaded = lhs.load_config(root / "config.json")
    check("config reloads done flags", sum(p["done"] for p in loaded["points"]) == 2)
    check("same_plan recognises its own run",
          lhs.same_plan(loaded, ROWS, [[p["P_w"], p["P_o"]] for p in loaded["points"]]))
    check("same_plan refuses another run", not lhs.same_plan(loaded, ROWS, g["points"][:5]))
    runner, calls = run_points(root, loaded)
    check("resume records only the pending points", calls["recordings"] == 3, calls)
    check("all done after resume", all(p["done"] for p in loaded["points"]))
    check("phase done", runner.phase == "done", runner.phase)
    csv_lines = (root / "lhs_points.csv").read_text().strip().splitlines()
    check("csv has a row per point", len(csv_lines) == 6, len(csv_lines))
    # A done point whose results vanished is re-queued on load.
    (root / loaded["points"][4]["folder"] / "results.json").unlink()
    _, again = lhs.load_config(root)
    check("missing results.json re-queues the point", not again["points"][4]["done"])

# ── the 8 vertices are run points, recorded first ──
print("vertices")
V = lhs.vertex_points(ROWS)
check("8 vertices, row by row (low then high)", len(V) == 8 and V[0] == [ROWS[0]["P_w"], ROWS[0]["P_o_low"]]
      and V[1] == [ROWS[0]["P_w"], ROWS[0]["P_o_high"]], V)
for design, boundary in (("lhs", False), ("cvt", False), ("cvt", True)):
    gv = lhs.generate(ROWS, 200, seed=5, design=design, boundary=boundary)
    run = gv["run_points"]
    check(f"{design}/{boundary}: vertices lead the run list", run[:8] == V and gv["n_vertices"] == 8)
    check(f"{design}/{boundary}: no setpoint is recorded twice",
          len({(round(a, 2), round(b, 2)) for a, b in run}) == len(run), len(run))
    check(f"{design}/{boundary}: design is still exactly N", len(gv["points"]) == 200, len(gv["points"]))
    check(f"{design}/{boundary}: every sample is still in the design",
          all(p in gv["points"] for p in run[8:]))
    inside = sum(1 for v in V if any(abs(v[0] - p[0]) < .011 and abs(v[1] - p[1]) < .011
                                     for p in gv["points"]))
    check(f"{design}/{boundary}: run = N + the vertices the design did not already hold",
          len(run) == 200 + 8 - inside, (len(run), inside))
gb = lhs.generate(ROWS, 200, seed=5, design="cvt", boundary=True)
check("boundary design holds all 8 vertices, so the run is exactly N", len(gb["run_points"]) == 200,
      len(gb["run_points"]))

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "run"
    root.mkdir()
    gv = lhs.generate(ROWS, 6, seed=2, design="lhs")
    gv_cfg = {**gv, "points": gv["run_points"]}
    cfg = lhs.new_config(root, gv_cfg, water_channel=0, oil_channel=1,
                         record={"duration_s": 0.05, "settle_s": 0.0, "fps": 30}, tracker={"name": "A"})
    kinds = [p["kind"] for p in cfg["points"]]
    check("config marks the first 8 as vertices", kinds == ["vertex"] * 8 + ["sample"] * 6, kinds)
    check("config records n_vertices", cfg["lhs"]["n_vertices"] == 8 and cfg["lhs"]["n"] == 6, cfg["lhs"])
    lhs.save_config(root, cfg)
    head = (root / "lhs_points.csv").read_text().splitlines()
    check("csv has a kind column", head[0].split(",")[1] == "kind" and head[1].split(",")[1] == "vertex", head[:2])
    check("csv result columns still line up", head[0].split(",")[7] == "duration_s", head[0])
    # The runner records vertices first even if the file lists them elsewhere.
    cfg["points"] = cfg["points"][8:] + cfg["points"][:8]
    for i, p in enumerate(cfg["points"]):
        p["i"] = i
    seen = []
    runner = lhs.LhsRunner()

    async def start_rec(folder):
        folder.mkdir(parents=True)
        return {"ok": True}

    async def stop_rec():
        return {"ok": True}
    hooks = lhs.RunnerHooks(set_pressures=lambda a, b: seen.append((a, b)), read_pressures=lambda: (1.0, 2.0),
                            reset_tracker=lambda: True, tracker_stats=FakeTracker().stats,
                            start_recording=start_rec, stop_recording=stop_rec)

    async def go():
        runner.start(root, cfg, hooks)
        await runner._task
    asyncio.run(go())
    check("vertices are recorded first", [list(x) for x in seen[:8]] == V, seen[:8])
    check("then the sample", len(seen) == 14, len(seen))
    first = cfg["points"][8]
    check("a vertex's results.json says so",
          json.loads((root / first["folder"] / "results.json").read_text())["kind"] == "vertex")
    check("status counts vertices", runner.status()["vertices_done"] == 8 and runner.status()["vertices_total"] == 8)
    # Old configs (no kind) still load, as samples.
    for p in cfg["points"]:
        p.pop("kind", None)
    (root / "config.json").write_text(json.dumps(cfg))
    _, old = lhs.load_config(root)
    check("a config without kinds loads as samples", {p["kind"] for p in old["points"]} == {"sample"})

# ── tracker: run stats and inverted polarity ──
LENGTH, WIDTH = 200, 40


def tracker(inverted):
    return ChannelTracker(
        name="A", type="array", enabled=True,
        # Drawn wall to wall across the channel (rows 10..29): the gates ARE the
        # channel, nothing is fitted behind the operator's back.
        start_gate=LineGate(point_a=(20.0, 10.0), point_b=(20.0, 29.0), name="Start"),
        end_gate=LineGate(point_a=(180.0, 10.0), point_b=(180.0, 29.0), name="End"),
        threshold=128, inverted=inverted)


def frame(x, inverted, w=16):
    """A channel with one droplet whose left edge is at x."""
    flow, drop = (20, 220) if inverted else (200, 30)
    img = np.full((WIDTH, LENGTH), 0 if not inverted else 255, np.uint8)
    img[10:30, :] = flow
    if x is not None:
        img[10:30, x:x + w] = drop
    return img


for inverted in (False, True):
    t = tracker(inverted)
    ts = 0.0
    for start in (40, 120):          # two droplets, each tracked over 6 frames
        for k in range(6):
            ts += 0.01
            t.evaluate(frame(start + 4 * k, inverted), timestamp=ts)
        ts += 0.01
        t.evaluate(frame(None, inverted), timestamp=ts)
    s = t.run_stats(1.0)
    tag = "inverted" if inverted else "normal"
    check(f"{tag}: counts both droplets", s["droplet_count"] == 2, s)
    check(f"{tag}: avg size near 16 px", s["avg_size_px"] and abs(s["avg_size_px"] - 16) < 3, s)
    check(f"{tag}: velocity ~400 px/s", s["avg_velocity_px_s"] and
          abs(s["avg_velocity_px_s"] - 400) < 60, s)
    # The first droplet is already in the channel on the first frame after the
    # reset, so it is measured but is not an arrival; the second arrives later.
    # Frames span 0.01 .. 0.14 s.
    check(f"{tag}: droplet on the first frame is not an arrival", s["arrivals"] == 1, s)
    check(f"{tag}: frequency = arrivals / tracker span",
          s["frequency_hz"] is not None and abs(s["frequency_hz"] - 1 / 0.13) < 0.05, s)
    t.reset_state()
    check(f"{tag}: reset clears run stats", t.run_stats(1.0)["droplet_count"] == 0
          and t.run_stats(1.0)["avg_size_px"] is None)

# ── um conversion and flow rate ──
from app.trackers import TrackerEngine, flow_rate, droplet_volume_nl
t = tracker(False)
ts = 0.0
for start in (40, 120):
    for k in range(6):
        ts += 0.01
        t.evaluate(frame(start + 4 * k, False), timestamp=ts)
    ts += 0.01
    t.evaluate(frame(None, False), timestamp=ts)
raw = t.run_stats(1.0)
check("uncalibrated: um values and flow are null, px kept",
      raw["avg_size_um"] is None and raw["avg_velocity_um_s"] is None
      and raw["flow_rate_nl_min"] is None and raw["avg_size_px"] is not None, raw)
# The width is the drawn gates' length (the 20 px channel, drawn 19 px apart).
gate_len = [float(np.hypot(g.point_b[0] - g.point_a[0], g.point_b[1] - g.point_a[1]))
            for g in (t.start_gate, t.end_gate)]
WIDTH_PX = t.channel_width_px()
check("channel width is the mean gate length", abs(WIDTH_PX - sum(gate_len) / 2) < 1e-9
      and 19 <= WIDTH_PX <= 23, (WIDTH_PX, gate_len))
t.um_per_px = 0.5
cal = t.run_stats(1.0)
check("calibrated, no depth: um filled, flow null",
      cal["avg_velocity_um_s"] == round(raw["avg_velocity_px_s"] * 0.5, 3)
      and cal["avg_size_um"] == round(raw["avg_size_px"] * 0.5, 3)
      and cal["flow_rate_nl_min"] is None and cal["depth_um"] is None, cal)
t.depth_um = 50
full = t.run_stats(1.0)
want_um3_s = (raw["avg_velocity_px_s"] * 0.5) * (math.pi / 4) * (WIDTH_PX * 0.5) * 50
check("flow = velocity x elliptical cross-section (pi/4 x width x depth)", abs(full["flow_rate_um3_s"] - want_um3_s) < 0.01
      and abs(full["flow_rate_nl_min"] - want_um3_s * 60e-6) < 1e-3, (full, want_um3_s))
check("px values unchanged by calibration", full["avg_velocity_px_s"] == raw["avg_velocity_px_s"]
      and full["avg_size_px"] == raw["avg_size_px"])
check("flow unit math", abs(flow_rate(100, 40, 1.0, 25)["flow_rate_nl_min"] - 100 * (math.pi / 4) * 40 * 25 * 60e-6) < 1e-9)
check("droplet volume = length x elliptical cross-section, in nL",
      abs(droplet_volume_nl(20, 40, 0.5, 40) - 10 * (math.pi / 4) * 20 * 40 * 1e-6) < 1e-12
      and droplet_volume_nl(20, 40, None, 40) is None and droplet_volume_nl(20, 40, 0.5, None) is None)
check("run_stats reports the mean droplet volume",
      full["avg_volume_nl"] is not None and abs(full["avg_volume_nl"] - droplet_volume_nl(
          raw["avg_size_px"], WIDTH_PX, 0.5, 50)) < 1e-5, full.get("avg_volume_nl"))
check("flow needs all four inputs", all(flow_rate(*a) is None for a in
      [(None, 40, 1, 25), (100, None, 1, 25), (100, 40, None, 25), (100, 40, 1, None), (100, 40, 1, 0)]))
tel = t.telemetry()
check("telemetry carries um/px, depth, width and flow", tel["um_per_px"] == 0.5 and tel["depth_um"] == 50
      and abs(tel["channel_width_px"] - WIDTH_PX) < 0.01 and tel["flow_rate_nl_min"] is not None, tel)
check("depth persists in as_dict, um/px does not", t.as_dict()["depth_um"] == 50 and "um_per_px" not in t.as_dict())
back = ChannelTracker.from_dict(t.as_dict())
check("depth survives from_dict", back.depth_um == 50)
check("bad depth is dropped", ChannelTracker.from_dict({**t.as_dict(), "depth_um": -3}).depth_um is None
      and ChannelTracker.from_dict({**t.as_dict(), "depth_um": "abc"}).depth_um is None)
eng = TrackerEngine()
eng.set_um_per_px(0.4)
eng.load_dict([t.as_dict()])
check("engine pushes um/px into loaded trackers", eng.get_tracker("A").um_per_px == 0.4)
eng.set_um_per_px(0.3)
check("engine updates trackers when the objective changes", eng.get_tracker("A").um_per_px == 0.3)
t.reset_state()
check("reset clears the live mean speed", t.telemetry()["avg_speed_px_s"] is None)

# A dark-flow channel: a dark stripe in a bright field. Narrow on purpose: the
# adaptive threshold marks pixels brighter than their 21 px neighbourhood, so
# the channel must be narrower than that window to read as a run at all.
bright = np.full((240, 400), 30, np.uint8)
bright[114:126, :] = 220
dark = 255 - bright
mids = ((60.0, 120.0), (340.0, 120.0))
ref = _detect_walls(bright, *mids)
check("bright channel found in normal polarity (reference)", ref is not None)
check("dark channel missed in normal polarity (the bug)", _detect_walls(dark, *mids) is None)
inv = _detect_walls(dark, *mids, inverted=True)
check("inverted wall detection finds the dark channel", inv is not None)
if ref is not None and inv is not None:
    same = all(np.allclose(np.asarray(a[0]), np.asarray(b[0])) and
               np.allclose(np.asarray(a[1]), np.asarray(b[1])) for a, b in zip(ref[:2], inv[:2]))
    check("inverted walls match the bright-channel walls", same)
check("inverted tracker still finds a bright channel (fallback)",
      _detect_walls(bright, *mids, inverted=True) is not None)

# Bright plugs in a flow as dark as its surroundings (a thresholded frame:
# black except the plugs). The channel itself is invisible, so the walls must
# come from the plugs' own edges. Negated-first detection found the halo around
# them instead, a quad ~2x the plug height that diluted the mean below the
# threshold: 0 detections where the same geometry in normal polarity gave 2.
def plugs(inv, plug=650, gap=200, frames=200):
    t = ChannelTracker(name="P", type="array", threshold=127, inverted=inv,
                       start_gate=LineGate(point_a=(67.0, 18.0), point_b=(67.0, 42.0), name="Start"),
                       end_gate=LineGate(point_a=(862.0, 18.0), point_b=(862.0, 42.0), name="End"))
    boxed = 0
    for k in range(frames):
        img = np.zeros((60, 1000), np.uint8)
        flow, drop = (0, 230) if inv else (230, 0)
        img[18:42, :] = flow
        for start in range(-2 * (plug + gap), 1000 + plug + gap, plug + gap):
            x = start + (k * 7) % (plug + gap)
            img[18:42, max(0, x):max(0, min(1000, x + plug))] = drop
        t.evaluate(img, timestamp=k * 0.01)
        boxed += bool(t._contours)
    return t._count, boxed
normal, inverted_ = plugs(False), plugs(True)
check("bright plugs in a dark flow: inverted detects them like normal", inverted_ == normal and normal[0] > 0,
      f"normal {normal}, inverted {inverted_}")
long_ = plugs(True, plug=900)
check("a plug longer than the array is never a complete pair", long_ == (0, 0), long_)


# ── partial detections ──
def partial_run(plug, gap, inv, partial, frames=400, step=7):
    t = ChannelTracker(name="P", type="array", threshold=127, inverted=inv, allow_partial=partial,
                       start_gate=LineGate(point_a=(67.0, 18.0), point_b=(67.0, 42.0), name="Start"),
                       end_gate=LineGate(point_a=(862.0, 18.0), point_b=(862.0, 42.0), name="End"))
    period, dashed = plug + gap, 0
    for k in range(frames):
        img = np.zeros((60, 1000), np.uint8)
        flow, drop = (0, 230) if inv else (230, 0)
        img[18:42, :] = flow
        for start in range(-3 * period, 1000 + period, period):
            x = start + (k * step) % period
            img[18:42, max(0, x):max(0, min(1000, x + plug))] = drop
        t.evaluate(img, timestamp=k * 0.01)
        dashed += any(c["partial"] for c in t._contours)
    return t.run_stats(), dashed


for inv in (False, True):
    tag = "inverted" if inv else "normal"
    off, _ = partial_run(900, 200, inv, False)
    on, dashed = partial_run(900, 200, inv, True)
    check(f"partial/{tag}: 900 px plug (> array) is never counted without it", off["droplet_count"] == 0, off)
    check(f"partial/{tag}: counted with it", on["droplet_count"] == 2, on)
    check(f"partial/{tag}: size = speed x gate time ~ 900 px",
          on["avg_size_px"] and abs(on["avg_size_px"] - 900) < 20 and on["size_source"] == "speed x gate time", on)
    check(f"partial/{tag}: speed from single edges ~ 700 px/s",
          on["avg_velocity_px_s"] and abs(on["avg_velocity_px_s"] - 700) < 15, on)
    check(f"partial/{tag}: open plug drawn as a partial box", dashed > 0, dashed)
    short_on, _ = partial_run(300, 200, inv, True)
    short_off, _ = partial_run(300, 200, inv, False)
    check(f"partial/{tag}: short droplets sized the same either way",
          abs(short_on["avg_size_px"] - short_off["avg_size_px"]) < 5, (short_on, short_off))
    # True rate: 700 px/s over a 500 px period = 1.4 Hz.
    check(f"partial/{tag}: inter-arrival frequency ~ 1.4 Hz",
          short_on["frequency_method"] == "inter-arrival" and abs(short_on["frequency_hz"] - 1.4) < 0.05, short_on)

# The pairing rule, edge by edge.
t = ChannelTracker(name="R", type="array", allow_partial=True)
t._speed = 100.0
for edge, ts in (("rising", 0.0),            # nothing held: plug was already there -> discard
                 ("falling", 1.0), ("falling", 2.0),   # second falling discards the first
                 ("rising", 2.5),            # pairs with the 2.0 falling: 0.5 s
                 ("falling", 3.0), ("rising", 3.2)):   # 0.2 s
    t._partial_gate_edge(edge, ts)
check("pairing: falling->rising counts, unmatched edges discard",
      t._count == 2 and t._partial_discards == 2, (t._count, t._partial_discards))
check("pairing: size = speed x duration of the matched pair",
      [round(x, 3) for x in t._run_est_sizes] == [50.0, 20.0], list(t._run_est_sizes))
t.reset_state()
check("pairing: reset clears partial state", t._partial_discards == 0 and t._pend_fall is None
      and not t._run_est_sizes)
check("allow_partial persists through as_dict/from_dict",
      ChannelTracker.from_dict(dict(tracker(False).as_dict(), allow_partial=True)).allow_partial)

print("\nFAILED: " + ", ".join(fails) if fails else "\nall checks passed")
sys.exit(1 if fails else 0)
