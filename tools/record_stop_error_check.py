#!/usr/bin/env python3
"""Error-path check: a recording that dies mid-session must say so.

The stop event carries {frames, rows, ok, failures, reason}. Until now only the
CLEAN path had ever been observed, because forcing an encoder failure in the lab
means actually breaking ffmpeg -- so the branch that exists to report a failed
session had never run. This makes it deterministic by killing the real ffmpeg
child partway through, then asserting the session's own events.jsonl records
ok:false with a reason of "error" and names the output that failed.

It runs against app.main directly (no server, no camera): the savers are real
and really encode, so this exercises the same stop() path the endpoint does.
"""
import asyncio
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.filters import get_pipeline, ingest_frame  # noqa: E402
from app.state import state  # noqa: E402
from app.video import VideoSaver  # noqa: E402

failures = []

# A thread that dies from an unhandled exception prints to stderr and is
# otherwise invisible -- which is exactly the shape of "the encoder died and
# nothing recorded it". Surfacing it here keeps a harness bug from being
# mistaken for the behaviour under test.
import threading  # noqa: E402

_thread_excs = []
threading.excepthook = lambda a: _thread_excs.append(
    f"{a.thread.name}: {a.exc_type.__name__}: {a.exc_value}")


def check(label, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  [{detail}]" if detail else ""))
    if not cond:
        failures.append(label)


async def run_case(kill: bool):
    """One recording. `kill` decides whether ffmpeg is murdered mid-session."""
    from app import main as M

    pipeline = get_pipeline()
    saved = [(f["name"], f["enabled"]) for f in pipeline.as_list()]
    for name, en in saved:
        pipeline.set(name, False, {})

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        session = root / "session"
        session.mkdir()

        savers = {}
        for nm, enc in (("raw", {"encoder": "ffv1"}),
                        ("processed", {"encoder": "ffv1"})):
            s = VideoSaver(nm)
            s.rec_mode = "gray8"
            # No set_fps() on purpose: the recording-rate governor samples the
            # source index and would drop most of the post-kill frames, so the
            # feeder never dequeues anything after ffmpeg dies and never sets
            # self.error. The error path would then go untested.
            ok = s.start(session / f"{nm}.mkv", fps=30, width=64, height=48,
                         is_16bit=False, settings=enc,
                         spool_dir=session / f".spool_{nm}",
                         # A real spool budget. With limit_bytes=0 the spool
                         # drops every frame the feeder has not read yet
                         # (video.py:240), so once ffmpeg is killed and stops
                         # draining, the post-kill frames never reach the feeder
                         # at all and it never observes the dead child.
                         limit_bytes=64 * 1024 * 1024)
            if not ok:
                raise SystemExit(f"{nm} saver would not start: {s.error}")
            savers[nm] = s

        M._raw_saver, M._proc_saver = savers["raw"], savers["processed"]
        M._record_session = session
        M._record_meta = {"fps": 30, "bit_depth": 8, "is16": False,
                          "camera_bit_depth": 8, "draw_roi": False,
                          "settings": {"encoder": "ffv1"}, "size": [64, 48],
                          "started": time.time(), "spool_limit_bytes": 0}
        from app.datalogger import DataLogger
        from app.state import bus, state_lock
        # The real state_lock, not None: DataLogger uses it as a context manager
        # on every row, and a None lock makes every frame raise and be dropped,
        # so the CSV silently stays empty.
        M._datalogger = DataLogger(str(session / "data.csv"), M._stage, pipeline,
                                   M._tracker_engine, state, state_lock)
        # Subscribe exactly as record_start does. Without this the stop path's
        # `bus.off` raises ValueError ("x not in list") inside the try, which
        # skips _datalogger.close() entirely -- so the stop event is never
        # written and the check below would be testing nothing.
        bus.on("command", M._datalogger.on_command)
        # P7H: recording is no longer a bus subscriber. The savers are fed by the
        # recording thread draining Q_rec_raw / Q_rec_filt, so this harness has to
        # start that thread and push frames into the feeds itself. `ingest_frame`
        # only fans out to the filtered feed, which would leave the raw spool empty
        # and let a zero-frame session report ok:true -- so the raw feed is fed
        # directly, which is what the capture thread does in production.
        M.start_recording_thread()
        from app.state import rec_feed_put, next_source_frame_n
        M._datalogger.on_command({"type": "record_start",
                                  "session": str(session), "fps": 30})
        with state_lock:
            state.recording = True

        frames = [np.full((48, 64), v, np.uint8) for v in range(12, 60)]
        for f in frames:
            n = next_source_frame_n()
            rec_feed_put("raw", f, n)
            ingest_frame(f, n)
        # Let the spool feeders pick the frames up.
        time.sleep(1.0)
        # Guard the harness itself: if no frame reached the spools, every
        # assertion below would "pass" for the wrong reason (a zero-frame
        # session reports ok:true because nothing failed).
        _st = savers["processed"].stats()
        if _st.get("captured", 0) == 0:
            raise SystemExit(
                "harness bug: no frames reached the savers, so this run would "
                "assert nothing. Check state.recording and the 'frame' bus.")

        if kill:
            # The real failure this test exists for: ffmpeg dies mid-session.
            # kill() only REQUESTS termination: poll() still returns None right
            # after it, and the feeder polls the child before every write
            # (video.py:464), so without waiting for the real exit the feeder
            # keeps seeing a live process and never records an error.
            killed = {}
            for nm, s in savers.items():
                proc = getattr(s, "process", None)
                if proc is None:
                    killed[nm] = "no-process"
                    continue
                if proc.poll() is None:
                    proc.kill()
                deadline = time.time() + 10
                while proc.poll() is None and time.time() < deadline:
                    time.sleep(0.02)
                killed[nm] = proc.poll()
            # With the child gone nothing drains its stdin, so the feeder's next
            # write blocks once the OS pipe buffer (64 KB) fills. A 64x48 frame
            # is ~3 KB, so a handful of extra frames is NOT enough to provoke the
            # BrokenPipe the feeder needs to see. Push well past the buffer.
            #
            # P7I: these must carry a real capture index. The recording thread
            # refuses to write a frame with no index -- it could never be joined
            # to a data.csv row -- so unstamped frames never reach the saver, the
            # feeder never dequeues, and the dead encoder is never noticed. That
            # is correct behaviour; the harness has to feed the real path.
            for v in range(40):
                n = next_source_frame_n()
                rec_feed_put("raw", np.full((48, 64), 200 + v, np.uint8), n)
                ingest_frame(np.full((48, 64), 200 + v, np.uint8), n)
            time.sleep(1.0)
            # Several frames after the death, so the feeder dequeues one and
            # notices the dead child before stop() closes the spool (a close
            # makes the feeder exit without ever checking proc.poll()).
            for v in (200, 210, 220, 230):
                n = next_source_frame_n()
                rec_feed_put("raw", np.full((48, 64), v, np.uint8), n)
                ingest_frame(np.full((48, 64), v, np.uint8), n)
                time.sleep(0.1)
            time.sleep(0.5)

        resp = await M.record_stop()
        for name, en in saved:
            pipeline.set(name, en, {})
        # Read the stop event INSIDE the tempdir. The assertions used to run
        # after the `with` block had already deleted the session folder, so they
        # saw no events.jsonl at all and every stop-event check failed for a
        # reason that had nothing to do with the code under test.
        return read_stop(session), resp


def read_stop(session: Path):
    # DataLogger derives the events file from the CSV path with_suffix
    # (datalogger.py:12), so data.csv -> data.events.jsonl. Looking for
    # "events.jsonl" finds nothing and every check below fails on a missing
    # file rather than on the behaviour under test.
    ev = session / "data.events.jsonl"
    if not ev.exists():
        return None
    for line in ev.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("type") == "recording_stop":
            return rec
    return None


# ── 1. clean stop still reports ok ──────────────────────────────────
stop_ok, resp_ok = asyncio.run(run_case(kill=False))
check("a clean stop still records ok:true",
      stop_ok is not None and stop_ok.get("ok") is True
      and stop_ok.get("reason") == "stop",
      json.dumps(stop_ok))
check("a clean stop's response is ok", resp_ok.get("ok") is True,
      json.dumps({k: resp_ok.get(k) for k in ("ok", "frames", "csv_rows")}))
check("a clean stop wrote CSV rows", (resp_ok.get("csv_rows") or 0) > 0,
      str(resp_ok.get("csv_rows")))

# ── 2. encoder death mid-session is reported as an error ─────────────
stop_err, resp_err = asyncio.run(run_case(kill=True))
check("an encoder death mid-session records ok:false",
      stop_err is not None and stop_err.get("ok") is False,
      json.dumps(stop_err))
check("the reason is 'error', not 'stop'",
      (stop_err or {}).get("reason") == "error",
      str((stop_err or {}).get("reason")))
check("the failing output is NAMED in failures",
      bool((stop_err or {}).get("failures")),
      json.dumps((stop_err or {}).get("failures")))
check("the response is NOT ok", resp_err.get("ok") is False,
      json.dumps({k: resp_err.get(k) for k in ("ok", "failures")}))
check("no worker thread died from an unhandled exception", not _thread_excs,
      "; ".join(_thread_excs))

print()
if failures:
    print(f"FAILED: {len(failures)} check(s)")
    sys.exit(1)
print("record-stop error-path checks passed")