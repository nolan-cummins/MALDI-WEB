#!/usr/bin/env python3
"""P7C: the capture thread must do grab + enqueue and nothing else.

The defect this guards is structural, so most of the check is a source scan:
`bus.emit` is synchronous, so any filter/tracker/recorder call still reachable
from the grab loop puts that whole stage back on the capture thread -- which is
the bug Phase 7 exists to remove, and which a runtime test cannot see because
the pipeline still *works*, just serially.

Two producers, not one. `VideoLoader.run` (app/camera.py) calls the same entry
point as `CameraThread._capture_loop`, so a check that only scanned the camera
loop would pass while every file-driven suite kept measuring the pre-split
path. That is the miss this file is shaped around.

The behavioural half drives the REAL pool, not a stub: a drop-oldest slot that
quietly accumulates, or a payload that loses its source index, would both look
correct from the call site.

Run: python tools/phase7c_thread_split_check.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8", errors="replace")


def _block_end(lines: list[str], start: int) -> int:
    """Index just past the block opened at `start`, by indentation.

    Searching for the next `def`/`class` line instead was wrong in both
    directions: inside a class it stopped a method body at the NEXT method, so
    a class body came back as little more than its `__slots__` line, and a
    function body ran on past its own end into the following method. Indentation
    is what actually delimits a Python block.
    """
    header = lines[start]
    indent = len(header) - len(header.lstrip())
    i = start + 1
    while i < len(lines):
        line = lines[i]
        if line.strip() and (len(line) - len(line.lstrip())) <= indent:
            break
        i += 1
    return i


def body(text: str, header: str) -> str:
    """Source of the block whose def/class line contains `header`.

    `header` may point at an indented method (`    def x(`) or a top-level one
    (`def x(` / `class X:`); the block's indent is taken from the line the match
    starts on, not from the header string.
    """
    at = text.index(header)
    line_no = text[:at].count("\n")
    lines = text.split("\n")
    end = _block_end(lines, line_no)
    return "\n".join(lines[line_no:end])


def code(text: str) -> str:
    """Source with COMMENTS removed, spacing and code otherwise untouched.

    Why not `tokenize`: these blocks are fragments of a module, not modules, so
    a tokenize-based blanker has to reconstruct byte spans across a text it
    cannot parse cleanly -- and when that arithmetic is off by a few columns it
    blanks a call argument and leaves the comment it was meant to remove, which
    then reports a defect that is not there. A failure mode that invents bugs is
    worse than the one it was written to prevent.

    The scanner tracks quote state so a `#` inside a string literal survives,
    which is the only case that matters here.
    """
    out = []
    for line in text.split("\n"):
        quote = None
        cut = None
        i = 0
        while i < len(line):
            ch = line[i]
            if quote:
                if ch == "\\":
                    i += 2
                    continue
                if line.startswith(quote, i):
                    i += len(quote)
                    quote = None
                    continue
            elif ch in "\"'":
                quote = '"""' if line.startswith(ch * 3, i) else ch
                i += len(quote)
                continue
            elif ch == "#":
                cut = i
                break
            i += 1
        out.append(line if cut is None else line[:cut].rstrip())
    return "\n".join(out)


failures: list[str] = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok: {name}")
    else:
        failures.append(f"{name} {detail}")
        print(f"FAIL: {name} {detail}")


CAMERA = read("app/camera.py")
FILTERS = read("app/filters.py")
STATE = read("app/state.py")
MAIN = read("app/main.py")

# ── 1. the capture loop is grab + enqueue only ───────────────────────
capture_loop = code(body(CAMERA, "    def _capture_loop("))
# Anchored on VideoLoader, not on `def run(self):` -- BOTH classes define one
# (CameraThread.run at ~379 just calls _capture_loop), and a plain header
# matched the wrong one, so every file-source assertion below was reading an
# empty loop and passing for the wrong reason.
video_loop = code(body(CAMERA, "class VideoLoader"))

for name, src in (("camera", capture_loop), ("video", video_loop)):
    check(f"the {name} loop does not call ingest_frame",
          "ingest_frame" not in src,
          "a direct call puts the whole filter chain back on the capture thread")
    check(f"the {name} loop does not broadcast",
          "broadcast_frame" not in src,
          "broadcast fans out to the bus, and bus.emit is synchronous")
    check(f"the {name} loop does not reach the tracker engine",
          "_tracker_engine" not in src and "process(" not in src)
    check(f"the {name} loop does not touch a saver or the spool",
          "_raw_saver" not in src and "_proc_saver" not in src
          and "write_frame" not in src)
    check(f"the {name} loop enqueues to Q_raw", "Q_raw.put(" in src)

# ── 2. the index is stamped at the grab, not downstream ──────────────
for name, src in (("camera", capture_loop), ("video", video_loop)):
    check(f"the {name} loop stamps source_frame_n itself",
          "next_source_frame_n()" in src,
          "minted further down the chain, the index can belong to another frame")
check("the capture index is no longer incremented in broadcast_frame",
      "_source_frame_n += 1" not in code(body(STATE, "def broadcast_frame(")),
      "it must be stamped at the grab, not at publish time")
check("next_source_frame_n exists in state.py",
      "def next_source_frame_n(" in STATE)

# ── 3. the pool is a reference hand-off, never a copy ────────────────
check("the enqueue path performs no frame copy",
      ".copy()" not in code(body(STATE, "    def put(self, frame")),
      "a 2.35 MB memcpy per frame at 165 fps is ~388 MB/s back on the "
      "capture thread, which is the whole cost this split removed")
check("the capture loop does not copy before enqueueing",
      ".copy()" not in capture_loop and ".copy()" not in video_loop)

# ── 4. the pool is bounded and never blocks the producer ─────────────
pool = code(body(STATE, "class FramePool:"))
check("the pool is a single slot, not an unbounded queue",
      "__slots__" in pool and "_item" in pool and "Queue" not in pool,
      "an unbounded pool turns a slow consumer into unbounded RAM")
check("an occupied slot is dropped rather than blocking",
      "if self._item is not None" in pool and "self._drops += 1" in pool)
check("the drop counter is on the drop path only",
      pool.count("_drops += 1") == 1,
      "counting a normal hand-off would make a healthy run report losses")
check("take() never blocks", "def take(self)" in pool and "wait(" not in pool)

# ── 5. the consumer exists and is wired ──────────────────────────────
check("a filter thread drains Q_raw", "def _filter_loop(" in FILTERS
      and "Q_raw" in code(body(FILTERS, "def _filter_loop(")))
check("ingest_frame is the filter thread's turn, not the producer's",
      "FILTER THREAD turn" in FILTERS)
check("ingest_frame enqueues to the second pool",
      "Q_filt.put(" in code(body(FILTERS, "def ingest_frame(")))
check("the publish timing stays in filters.py",
      'timings.record("Publish", "broadcast"' in FILTERS,
      "tools/phase4_perf_check.py asserts this exact string")
check("the filter thread starts at app startup",
      "start_filter_thread()" in code(body(MAIN, "async def startup(")))
check("the filter thread stops at app shutdown",
      "stop_filter_thread()" in code(body(MAIN, "async def shutdown(")))
check("both pools are emptied on a source switch",
      "Q_raw.clear()" in MAIN and "Q_filt.clear()" in MAIN,
      "a straggler from the dead source would otherwise be published by the "
      "new one")

# ── 6. the drop counters are reported, not just collected ────────────
check("pool drop counters reach /api/state",
      "pool_drops_raw" in STATE and "pool_drops_filtered" in STATE)
check("the raw drop counter is published by the capture thread",
      "state.pool_drops_raw = Q_raw.drops" in CAMERA)
check("the filtered drop counter is published by the pool's producer",
      "state.pool_drops_filtered = Q_filt.drops" in FILTERS)

# ── 7. the real pool, driven ─────────────────────────────────────────
# A stub would pass a source scan and still let the semantics rot.
import numpy as np  # noqa: E402

from app.state import FramePool  # noqa: E402

p = FramePool("t")
check("an empty pool yields nothing", p.take() is None)

a = np.zeros((4, 4), np.uint8)
b = np.ones((4, 4), np.uint8)
p.put(a, 7)
item = p.take()
check("the payload carries its source index unchanged", item[1] == 7,
      f"got {item[1]}")
check("the payload is the caller's array, by reference", item[0] is a,
      "a copy here is the cost this pool exists to avoid")

p.put(a, 1)
p.put(b, 2)                      # overwrites without the consumer draining
check("a full pool counts exactly one drop", p.drops == 1, f"drops={p.drops}")
check("the newest frame wins, not the oldest",
      p.take()[0] is b and p.take() is None,
      "drop-oldest means the ARRIVING frame survives")

n = 500
p.reset_drops()
for i in range(n):
    p.put(np.zeros((4, 4), np.uint8), i)
check("repeated overruns drop every time, and only the newest survives",
      p.drops == n - 1 and p.take()[1] == n - 1, f"drops={p.drops}")
p.put(np.zeros((4, 4), np.uint8), 0)
check("a drain then a put is a normal hand-off, not a drop",
      p.drops == n - 1, f"drops={p.drops}")

p.clear()
p.reset_drops()
check("clear empties the slot", p.take() is None)
check("reset_drops zeroes the counter", p.drops == 0)

# ── 8. the filter thread actually turns frames over ───────────────────
from app.filters import start_filter_thread, stop_filter_thread  # noqa: E402
from app.state import Q_raw, Q_filt  # noqa: E402

Q_raw.clear()
Q_filt.clear()
start_filter_thread()
start_filter_thread()          # idempotent: a second start must not double up
try:
    Q_raw.put(np.full((32, 48), 120, np.uint8), 101)
    deadline = time.time() + 3.0
    got = None
    while time.time() < deadline:
        got = Q_filt.take()
        if got is not None:
            break
        time.sleep(0.005)
    check("a frame enqueued by the producer reaches the second pool",
          got is not None, "the filter thread drained nothing in 3 s")
    if got is not None:
        check("the index survives the thread hop", got[1] == 101,
              f"got {got[1]}")
        check("the filter thread published a real frame",
              getattr(got[0], "size", 0) == 32 * 48, str(getattr(got[0], "shape", None)))
finally:
    stop_filter_thread()

stop_filter_thread()          # stopping twice must also be safe

print(f"\n{'FAILURES: ' + ', '.join(failures) if failures else 'phase 7C thread-split checks passed'}")
sys.exit(1 if failures else 0)