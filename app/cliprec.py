"""Split recording for Array-wise: one raw clip per grid cell, no dead time.

The normal recorder cannot overlap with itself: one global saver pair, Start
refused while the last session encodes, and a Stop that joins a thread and
settles for up to two seconds. A cell-by-cell run cannot afford any of that
between cells, so clips take their own path:

    arm    (worker thread, ahead of time) start the clip's ffmpeg and its
           data logger. ffmpeg then idles on stdin. One clip is always armed.
    open   state.rec_clip = clip. From the next frame the capture thread
           queues frames for it. One attribute write.
    close  state.rec_clip = None, and an END marker goes on the feed.
    drain  (one thread, for the life of the server) moves frames from the feed
           to each clip's spool and data logger. On END, the clip is handed to
           a finalize thread: its last frame is already through, because the
           marker travelled the same FIFO.
    finalize  drain the spool, close ffmpeg, close the data files, write
           clip.json, name the folder after the cell.

Nothing between open and close waits on an encoder. A frame that does not fit
in the feed is dropped and counted; the clip is then marked lossy. The run is
never held up for the recorder.

A clip folder is a normal session folder minus processed.mkv: raw.mkv,
raw.frames.csv, data.csv, data_frames.csv, data_hardware.csv,
data.events.jsonl, clip.json.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .state import Q_rec_clip, bus, rec_clip_end, rec_clip_release, state


class ClipError(RuntimeError):
    pass


@dataclass
class Clip:
    folder: Path                 # clip_<seq> while pending; clip_<seq>_<cell> once saved
    saver: Any                   # a started VideoSaver
    logger: Any                  # a DataLogger writing into `folder`
    to_payload: Callable         # (frame, saver) -> what the saver's spool expects
    meta: dict = field(default_factory=dict)
    key: str | None = None
    dropped: int = 0             # frames refused at the feed or the spool
    error: str = ""
    on_saved: Callable | None = None   # called from the finalize thread with the result


_drain_thread: threading.Thread | None = None
_drain_lock = threading.Lock()


def _ensure_drain() -> None:
    global _drain_thread
    with _drain_lock:
        if _drain_thread is None or not _drain_thread.is_alive():
            _drain_thread = threading.Thread(target=_drain, name="clip-recorder", daemon=True)
            _drain_thread.start()


def _drain() -> None:
    while True:
        clip, frame, n, t_ns, size = Q_rec_clip.get()
        try:
            if frame is None:        # END: every frame of this clip came before it
                threading.Thread(target=_finalize, args=(clip,), name="clip-finalize",
                                 daemon=True).start()
                continue
            payload = clip.to_payload(frame, clip.saver)
            if payload is None or not clip.saver.write_frame(payload, n):
                clip.dropped += 1
            clip.logger.on_frame(frame, source_frame=n, perf_ns=t_ns)
        except Exception as exc:     # one bad frame must not end the thread
            clip.error = clip.error or f"{type(exc).__name__}: {exc}"
        finally:
            rec_clip_release(size)


def _finalize(clip: Clip) -> None:
    """Runs on its own thread: seconds of encoding, none of it on the run's path."""
    info = {"clip_state": "done"}
    try:
        clip.saver.stop()                        # drains the spool, closes ffmpeg
        stats = clip.saver.stats()
        clip.saver.write_sidecars(clip.folder)
        dropped = clip.dropped + int(stats.get("dropped", 0) or 0)
        frames = int(stats.get("written", stats.get("captured", 0)) or 0)
        error = clip.error or stats.get("error") or ""
        clip.logger.close({"frames": frames, "ok": not error, "reason": "clip_close"})
        info.update(frames=frames, frames_dropped=dropped, lossy=dropped > 0)
        if error:
            info.update(clip_state="failed", clip_error=str(error))
        (clip.folder / "clip.json").write_text(json.dumps(
            {"cell": clip.key, **clip.meta, **info, "files": sorted(
                p.name for p in clip.folder.iterdir() if p.is_file())}, indent=1))
        if clip.key:
            final = clip.folder.with_name(f"{clip.folder.name}_{clip.key}")
            # Windows refuses to rename a folder while anything holds a file in
            # it, and a fresh 70 MB raw.mkv is what antivirus and the search
            # indexer open: on the rig 3 clips in 20 kept their number-only
            # name. Their hold is brief, so try again for a few seconds.
            for attempt in range(25):
                try:
                    os.replace(clip.folder, final)
                    clip.folder = final
                    break
                except OSError:
                    time.sleep(0.2)              # finalize thread: costs the run nothing
            # else: it keeps its number-only name; clip.json and the run say which cell
        info["clip"] = f"{clip.folder.parent.name}/{clip.folder.name}"
    except Exception as exc:
        info = {"clip_state": "failed", "clip_error": f"{type(exc).__name__}: {exc}"}
    if clip.on_saved is not None:
        clip.on_saved(info)


def _discard(clip: Clip) -> None:
    """An armed clip that was never opened: stop it and remove its folder."""
    try:
        clip.saver.stop()
        clip.logger.close({"reason": "unused"})
    finally:
        shutil.rmtree(clip.folder, ignore_errors=True)



class ClipSession:
    """The clips of one run, in `run_dir`. `build(folder)` makes a started Clip
    and may block (it launches ffmpeg), so it only ever runs on a worker thread.
    Everything else here is called on the event loop."""

    def __init__(self, run_dir: Path, build: Callable[[Path], Clip]):
        self.run_dir, self._build = Path(run_dir), build
        self._loop = asyncio.get_running_loop()
        self._armed: Clip | None = None
        self._arming: asyncio.Future | None = None
        self._arm_error = ""
        self._open: Clip | None = None
        self._saving: set = set()            # asyncio.Events of clips still encoding
        self._seq = 0
        self._finished = False
        _ensure_drain()

    @property
    def ready(self) -> bool:
        return self._armed is not None

    def _start_arming(self) -> None:
        if self._arming is not None or self._armed is not None or self._finished:
            return
        self._seq += 1
        folder = self.run_dir / f"clip_{self._seq:04d}"
        fut = self._arming = self._loop.run_in_executor(None, self._build, folder)

        def armed(done):
            self._arming = None
            try:
                clip = done.result()
            except Exception as exc:
                self._arm_error = str(exc) or type(exc).__name__
                return
            if self._finished:               # the run ended while this one started
                self._loop.run_in_executor(None, _discard, clip)
            else:
                self._armed = clip
        fut.add_done_callback(armed)

    async def arm(self) -> None:
        """Wait until a clip is armed. Instant when one already is."""
        t0 = time.perf_counter()
        while self._armed is None:
            if self._finished:
                raise ClipError("The clip session has ended")
            self._arm_error = ""
            self._start_arming()
            if self._arming is not None:
                await asyncio.wait([self._arming])
                await asyncio.sleep(0)       # let the done-callback run
            if self._arm_error:
                raise ClipError(f"Could not start a clip: {self._arm_error}")
        self.arm_wait_s = time.perf_counter() - t0

    def open(self, key: str, on_done: Callable[[dict], None], meta: dict | None = None,
             end_meta: dict | None = None) -> dict:
        """Start recording into the armed clip. Returns what to note in the
        run now; `on_done(info)` follows, on the event loop, once it is saved.
        `meta` (the cell's variable values) goes into clip.json. A clip still
        open is closed (with `end_meta`) once the gate has moved on, so the two
        are one continuous recording cut in two."""
        clip, self._armed = self._armed, None
        if clip is None:
            raise ClipError("No clip is armed")
        clip.key = key
        clip.meta.update(meta or {})
        clip.meta.update(opened_perf_ns=time.perf_counter_ns(), opened_unix=time.time())
        saved = asyncio.Event()
        self._saving.add(saved)

        def on_saved(info):                  # finalize thread -> event loop
            def deliver():
                on_done(info)
                saved.set()
                self._saving.discard(saved)
            self._loop.call_soon_threadsafe(deliver)
        clip.on_saved = on_saved
        bus.on("command", clip.logger.on_command)
        clip.logger.on_command({"type": "clip_open", "cell": key})
        prev, self._open = self._open, clip
        state.rec_clip = clip                # the gate: frames flow from here
        if prev is not None:                 # handed over: no frame between the two
            self._end(prev, end_meta)
        self._start_arming()                 # the next one, well ahead of need
        return {"clip": f"{self.run_dir.name}/{clip.folder.name}_{key}", "clip_state": "encoding",
                "lossy": False, "frames_dropped": 0}

    def note(self, event: dict) -> None:
        """An event (a trigger edge) into the open clip's data.events.jsonl."""
        if self._open is not None:
            self._open.logger.on_command(event)

    def close(self, meta: dict | None = None) -> None:
        """Stop recording into the open clip. It encodes in the background.
        `meta` is added to its clip.json."""
        clip, self._open = self._open, None
        if clip is None:
            return
        state.rec_clip = None                # the gate shuts: no later frame is queued
        self._end(clip, meta)

    def _end(self, clip: Clip, meta: dict | None) -> None:
        clip.meta.update(meta or {})
        clip.meta["closed_perf_ns"] = time.perf_counter_ns()
        clip.logger.on_command({"type": "clip_close", "cell": clip.key})
        bus.off("command", clip.logger.on_command)
        rec_clip_end(clip)

    async def finish(self) -> None:
        """End the session: close, drop the spare armed clip, and wait for
        every clip to be saved."""
        self._finished = True
        self.close()
        if self._arming is not None:
            await asyncio.wait([self._arming])
            await asyncio.sleep(0)
        clip, self._armed = self._armed, None
        if clip is not None:
            await self._loop.run_in_executor(None, _discard, clip)
        for saved in list(self._saving):
            await saved.wait()
        try:
            self.run_dir.rmdir()             # only if nothing was ever recorded
        except OSError:
            pass
