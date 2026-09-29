#!/usr/bin/env python3
"""Live proof that a paused video keeps streaming its last frame.

The static P5 check can only assert the generator *mentions* video_paused. The
defect it guards against was purely temporal: a 5 s gap with no new bytes was
read as a dead source and replaced the picture with the NO CAMERA SIGNAL
placeholder. So this test pauses the video well past that timeout and requires
real, distinct JPEG parts to keep arriving.

Usage: python3 tools/phase5_paused_stream_check.py [base_url]
"""
from __future__ import annotations
import hashlib, json, sys, threading, time, urllib.error, urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
PAUSE_SECONDS = 8.0          # must exceed the 5 s generator timeout
PROBE_SECONDS = 4.0          # sample the stream while still paused
BOUNDARY = b"--frame"


def post(path: str) -> int:
    request = urllib.request.Request(BASE + path, method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def get(path: str):
    with urllib.request.urlopen(BASE + path, timeout=10) as response:
        return json.loads(response.read().decode())


def state() -> dict:
    return get("/api/state")


def collect(seconds: float, sink: list) -> None:
    """Read multipart parts for `seconds`, recording size + digest of each."""
    with urllib.request.urlopen(BASE + "/stream.mjpeg", timeout=seconds + 15) as stream:
        buffer = b""
        deadline = time.time() + seconds
        while time.time() < deadline:
            chunk = stream.read(65536)
            if not chunk:
                break
            buffer += chunk
            while BOUNDARY in buffer:
                part, buffer = buffer.split(BOUNDARY, 1)
                head, sep, body = part.partition(b"\r\n\r\n")
                if not sep or b"image/jpeg" not in head.lower():
                    continue
                body = body.rsplit(b"\r\n", 1)[0]
                if len(body) > 100:
                    sink.append((len(body), hashlib.sha1(body).hexdigest()))


def main() -> int:
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        if not ok:
            failures.append(f"{name} {detail}".strip())
            print(f"FAIL: {name} {detail}".strip())
        else:
            print(f"ok: {name}")

    check("load a video", post("/api/camera/start?filepath=recordings/test.mkv") == 200)
    time.sleep(1.5)
    check("source is video", state().get("source", {}).get("type") == "video",
          str(state().get("source")))

    live: list = []
    watcher = threading.Thread(target=collect, args=(3.0, live), daemon=True)
    watcher.start(); watcher.join(20)
    check("live video streams frames", len(live) >= 15, f"got {len(live)} parts in 3s")
    check("live frames are distinct", len({digest for _, digest in live}) >= 15,
          f"{len({d for _, d in live})} distinct of {len(live)}")

    check("pause accepted", post("/api/video/pause") == 200)
    time.sleep(0.6)
    check("state reports paused", state()["source"].get("video_paused") is True)

    print(f"... holding pause for {PAUSE_SECONDS:.0f}s (generator timeout is 5s)")
    time.sleep(PAUSE_SECONDS)

    held: list = []
    watcher = threading.Thread(target=collect, args=(PROBE_SECONDS, held), daemon=True)
    watcher.start(); watcher.join(PROBE_SECONDS + 20)

    check("paused stream still delivers parts", len(held) > 0,
          "placeholder or disconnect: the paused stream went silent")
    check("paused frames are the retained image", len({d for _, d in held}) <= 2,
          f"{len({d for _, d in held})} distinct images while paused")
    check("paused frames are not the placeholder", bool(held) and all(size > 5000 for size, _ in held),
          "a very small part suggests the NO CAMERA SIGNAL placeholder")

    check("resume accepted", post("/api/video/resume") == 200)
    time.sleep(1.0)
    check("state reports running", state()["source"].get("video_paused") is False)
    after: list = []
    watcher = threading.Thread(target=collect, args=(3.0, after), daemon=True)
    watcher.start(); watcher.join(20)
    check("playback resumes with fresh frames", len({d for _, d in after}) >= 15,
          f"{len({d for _, d in after})} distinct of {len(after)}")

    check("restart returns to the start", post("/api/video/restart") == 200)
    time.sleep(0.8)
    check("return to camera accepted", post("/api/camera/live") == 200)
    time.sleep(1.0)
    check("source leaves video", state()["source"].get("type") != "video",
          str(state()["source"]))

    print()
    if failures:
        print(f"{len(failures)} paused-stream checks FAILED")
        return 1
    print("all paused-stream checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
