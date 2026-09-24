#!/usr/bin/env python3
"""Headless smoke test against a running MALDI-WEB server (sim mode).

Usage: python3 tools/smoke_test.py [base_url]
Default base: http://localhost:8765
Exits non-zero on the first failed assertion.
"""
import json
from pathlib import Path
import sys
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8765"
_checks = 0


def req(method, path, body=None):
    r = urllib.request.Request(BASE + path, method=method,
                               headers={"Content-Type": "application/json"})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
    try:
        with urllib.request.urlopen(r, data=data, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def check(name, cond, info=""):
    global _checks
    _checks += 1
    if not cond:
        print(f"FAIL: {name} {info}")
        sys.exit(1)
    print(f"ok: {name}")


def main():
    # state
    s, st = req("GET", "/api/state")
    check("state 200", s == 200)
    check("sim mode", st.get("sim") is True)
    check("camera streaming", st.get("devices", {}).get("camera") in ("streaming", "video"))

    # camera settings
    s, r = req("POST", "/api/camera/settings", {"exposure": 40, "gain": 5})
    check("camera/settings 200", s == 200, str(r))
    s, info = req("GET", "/api/camera/info")
    check("exposure applied", info.get("exposure") == 40, str(info))
    s, r = req("POST", "/api/camera/settings", {"bogus": 1})
    check("camera/settings 400 on unknown", s == 400)

    # pumps
    s, p = req("GET", "/api/pumps")
    check("pumps 200", s == 200)
    check("pump ranges present", isinstance(p.get("ranges"), list))
    if p.get("num_channels"):
        s, r = req("POST", "/api/pumps/0/pressure?value=123")
        check("pump set 200", s == 200)

    # stage
    s, sg = req("GET", "/api/stage")
    check("stage 200", s == 200)
    check("stage settings present", "x" in (sg.get("settings") or {}), str(sg))
    s, r = req("POST", "/api/stage/settings", {"axis": "x", "speed": 800, "accel": 400, "stepsize": 50})
    check("stage/settings 200", s == 200, str(r))
    check("stepsize stored", r.get("settings", {}).get("stepsize") == 50)
    s, r = req("POST", "/api/stage/settings", {"axis": "w"})
    check("stage/settings 400 bad axis", s == 400)
    s, r = req("POST", "/api/stage/move_abs?axis=x&value=100")
    check("stage move_abs 200", s == 200)
    time.sleep(0.2)
    s, sg2 = req("GET", "/api/stage")
    check("stage position updated", abs(sg2["x"] - 100) < 1e-6, str(sg2))

    # structured errors (P4): unknown route returns JSON {detail}
    s, r = req("GET", "/api/nope")
    check("404 structured", s == 404 and "detail" in r, str(r))

    # filters
    s, f = req("GET", "/api/filters")
    check("filters 200", s == 200 and len(f.get("filters", [])) >= 8)
    check("filter schema", all("params_schema" in x for x in f["filters"]))
    s, r = req("POST", "/api/filters/set", {"name": "clahe", "enabled": True, "params": {"clip_limit": 3}})
    check("filter set 200", s == 200 and r.get("filter", {}).get("enabled") is True, str(r))
    s, f2 = req("GET", "/api/filters")
    clahe = next(x for x in f2["filters"] if x["name"] == "clahe")
    check("filter param applied", clahe["params"]["clip_limit"] == 3 and clahe["enabled"])
    s, r = req("POST", "/api/filters/set", {"name": "nope", "enabled": True})
    check("filter set 400 unknown", s == 400)
    s, r = req("POST", "/api/filters/set", {"name": "clahe", "enabled": False})
    check("filter disable", s == 200)
    s, r = req("GET", "/api/histogram")
    check("histogram bins", s == 200 and len(r.get("bins", [])) == 256)
    s, r = req("POST", "/api/histogram/roi", {"roi": [10, 10, 200, 200]})
    check("hist roi set", s == 200 and r.get("roi") == [10, 10, 200, 200])
    s, r = req("POST", "/api/histogram/roi", {"roi": None})
    check("hist roi clear", s == 200 and r.get("roi") is None)
    # v3: source management
    s, r = req("POST", "/api/system/restart-camera")
    check("restart camera", s == 200 and r.get("ok"), str(r))
    s, r = req("POST", "/api/devices/refresh")
    check("devices refresh", s == 200 and "sim" in r, str(r))
    time.sleep(2)
    # v3: filters actually applied to broadcast frames
    import urllib.request as _u
    j1 = _u.urlopen("http://127.0.0.1:8765/api/screenshot", timeout=10).read()
    s, r = req("POST", "/api/filters/set", {"name": "gaussian", "enabled": True, "params": {"kernel": 31, "sigma": 9}})
    time.sleep(1.0)
    j2 = _u.urlopen("http://127.0.0.1:8765/api/screenshot", timeout=10).read()
    import hashlib as _hl
    h1, h2 = _hl.md5(j1).hexdigest(), _hl.md5(j2).hexdigest()
    check("filter changes output", h1 != h2, f"{h1[:8]} vs {h2[:8]}")
    req("POST", "/api/filters/set", {"name": "gaussian", "enabled": False})
    # v3: compressed recording → playable .mkv
    s, r = req("POST", "/api/record/start", {"target_fps": 30, "compress": True, "bit_depth": 8, "save_location": "smoke_compressed.mkv"})
    check("record start compress", s == 200 and r.get("path", "").endswith(".mkv"), str(r))
    time.sleep(3)
    s, r = req("POST", "/api/record/stop")
    mkv = Path(__file__).resolve().parent.parent / "recordings" / "smoke_compressed.mkv"
    check("compressed mkv exists", mkv.exists() and mkv.stat().st_size > 10000)
    # v3: keyboard jog endpoint (WS) covered by UI test; camera settings bit_depth accepted
    s, r = req("POST", "/api/camera/settings", {"bit_depth": 8})
    check("camera bit_depth accepted", s == 200, str(r))

    # scripts CRUD + run
    cmds = [{"set_pressure": {"channel": 0, "pressure": 50}}, {"wait": 100},
            {"set_pressure": {"channel": 0, "pressure": 0}}]
    s, r = req("PUT", "/api/scripts/smoke_test", {"commands": cmds})
    check("script save", s == 200)
    s, r = req("GET", "/api/scripts/smoke_test")
    check("script load", s == 200 and r.get("script") == cmds)
    s, r = req("POST", "/api/scripts/smoke_test/run")
    check("script run", s == 200)
    s, r = req("POST", "/api/scripts/stop")
    check("script stop", s == 200)
    s, r = req("DELETE", "/api/scripts/smoke_test")
    check("script delete", s in (200, 404))

    # trackers
    s, t = req("GET", "/api/trackers")
    check("trackers 200", s == 200 and isinstance(t.get("trackers"), list))

    # screenshot
    with urllib.request.urlopen(BASE + "/api/screenshot", timeout=10) as resp:
        check("screenshot jpeg", resp.headers["Content-Type"] == "image/jpeg"
              and int(resp.headers.get("Content-Length", 0)) > 1000)

    # MJPEG stream produces bytes
    with urllib.request.urlopen(BASE + "/stream.mjpeg", timeout=5) as resp:
        chunk = resp.read(4096)
        check("mjpeg bytes", chunk.startswith(b"--frame\r\n"), chunk[:20])

    print(f"\nALL {_checks} CHECKS PASSED")


if __name__ == "__main__":
    main()