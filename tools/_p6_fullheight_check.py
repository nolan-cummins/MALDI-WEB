#!/usr/bin/env python3
"""Full-height exposure probe: the sweep ran at 300px, not 1216. This asks the
real question -- what exposure gives >200 fps at FULL height with zero drops?"""
import json, sys, time, urllib.request as u

B = "http://127.0.0.1:8765"


def get(p):
    return json.loads(u.urlopen(B + p).read().decode())


def put(p, **kw):
    r = u.Request(B + p, data=json.dumps(kw).encode(),
                  headers={"Content-Type": "application/json"}, method="POST")
    return json.loads(u.urlopen(r).read().decode())


def sample(hold=6.0):
    time.sleep(0.5)
    a = get("/api/state")
    d0 = a["frames_dropped"]
    t0 = time.perf_counter()
    time.sleep(hold)
    b = get("/api/state")
    return {"fps": round(b["fps_measured"], 1),
            "dropped": b["frames_dropped"] - d0,
            "secs": round(time.perf_counter() - t0, 2),
            "filter_ms": b.get("filter_timings_ms")}


info = get("/api/camera/info")
print(f"BEFORE {info['width']}x{info['height']} exp={info['exposure']}")
orig = (info["width"], info["height"], info["exposure"])
try:
    put("/api/camera/settings", height=1216)
    info = get("/api/camera/info")
    print(f"FULL HEIGHT {info['width']}x{info['height']}\n")
    print(f"{'exposure':>9} {'fps':>8} {'dropped':>8}")
    for e in (8.0, 5.0, 3.0):
        put("/api/camera/settings", exposure=e)
        ap = get("/api/camera/info")
        s = sample()
        flag = "  <-- PASS" if s["fps"] > 200 and s["dropped"] == 0 else ""
        print(f"{ap['exposure']:>9} {s['fps']:>8} {s['dropped']:>8}{flag}")

    # Fresh per-stage profile at full height, trackers ACTIVE (they always are --
    # main.py:2027 is not inside `if state.recording`).
    #
    # `ms` is an EMA, not a cumulative average (timings.py:126), so it cannot be
    # differenced between snapshots -- doing that produces nonsense. The right
    # move is to let it CONVERGE at a fixed configuration and read it straight
    # out; a 8 s settle is ample for the alpha used there.
    def rows_now():
        t = get("/api/timings")
        out = []
        for grp, entries in t["groups"].items():
            for name, s in entries.items():
                if s.get("live"):
                    out.append((s["ms"], grp, name, s["last"], s["max"]))
        return out

    print("\nPer-stage cost at full height, EMA settled, trackers running:")
    time.sleep(8.0)
    a = get("/api/state")
    d0 = a["frames_dropped"]
    t0 = time.perf_counter()
    time.sleep(6.0)
    b = get("/api/state")
    rows = rows_now()

    fps = b["fps_measured"]
    budget = 1000 / fps if fps else 0
    print(f"  fps={fps:.1f} dropped={b['frames_dropped'] - d0} "
          f"budget={budget:.2f} ms/frame\n")
    print(f"  {'avg ms':>8} {'last':>8} {'max':>8}  stage")
    for ms, grp, name, last, mx in sorted(rows, reverse=True):
        print(f"  {ms:>8.3f} {last:>8.3f} {mx:>8.3f}  {grp}.{name}")
    tl = [r for r in rows if r[1] == "Total" and r[2] == "frame_total"]
    if tl:
        print(f"\n  frame_total = {tl[0][0]:.3f} ms/frame  vs budget {budget:.2f} ms")
finally:
    put("/api/camera/settings", width=orig[0], height=orig[1], exposure=orig[2])
    print("\nRESTORED", get("/api/camera/info"))