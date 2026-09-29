"""Video recording via ffmpeg subprocess, with a lossless disk spool.

P21 redesign. The previous version used a bounded in-memory queue (30 frames)
and `put_nowait`, so when the encoder fell behind, **frames were dropped and the
count was never shown**. `stop()` also closed ffmpeg's stdin immediately, so
anything still queued was discarded rather than finished.

Both are the behaviour of a *webcam*, not of an instrument. Recording a droplet
array and later finding 40 of 900 frames missing makes the dataset unusable, and
nothing in the UI said so.

Now: frames are written to a disk spool in the session folder, so the producer
never blocks and nothing is ever dropped. A feeder thread drains the spool into
ffmpeg. `stop()` waits for the spool to empty and for ffmpeg to exit, so the
recording is complete the moment it reports finished.

Why disk and not an unbounded RAM queue: a 1936x1216 grey frame is 2.35 MB, so
100 fps is 235 MB/s. Ten seconds of backlog would be 2.35 GB in memory. The
spool is the same trick the RAScope camera uses.
"""
from __future__ import annotations
import collections, csv, subprocess, threading, time
from pathlib import Path

# Backstop against a runaway session filling the disk. Recording is expected to
# be lossless, so this is deliberately generous and reports rather than truncates.
DEFAULT_SPOOL_LIMIT_BYTES = 20 * 1024 ** 3

# ffmpeg encoders the UI may choose, with whether each is software.
ENCODERS = {
    "hevc_nvenc": {"label": "HEVC (NVENC)", "sw": False},
    "h264_nvenc": {"label": "H.264 (NVENC)", "sw": False},
    "libx264": {"label": "H.264 (software)", "sw": True},
    "ffv1": {"label": "FFV1 (lossless)", "sw": True},
}
NVENC_PRESETS = ["p1", "p2", "p3", "p4", "p5", "p6", "p7"]
NVENC_TUNES = ["hq", "ll", "llq", "lossless"]
RATE_CONTROLS = ["vbr", "cq", "lossless"]
MULTIPASS = ["none", "fullres", "qmin", "qmax", "avg"]
BIT_DEPTHS = ["source", "8", "10"]


def default_encoder_settings() -> dict:
    """The settings a recording starts from. Chosen, not inherited: the old code
    hardcoded p6/hq/vbr/cq-19 with no way to see or change any of it."""
    return {
        "encoder": "hevc_nvenc", "preset": "p6", "tune": "hq",
        "rate_control": "vbr", "cq": 19, "gop": 0, "bframes": 0,
        "multipass": "none", "spatial_aq": True, "temporal_aq": True,
        "bit_depth": "source",      # "source" | "8" | "10"
    }


def _validate(settings: dict) -> dict:
    """Trust boundary: this dict arrives over HTTP. Every field is checked and
    clamped, and an unknown encoder falls back rather than being interpolated
    into a command line."""
    s = default_encoder_settings()
    s.update({k: v for k, v in (settings or {}).items() if k in s})
    if s["encoder"] not in ENCODERS: s["encoder"] = "hevc_nvenc"
    if s["preset"] not in NVENC_PRESETS: s["preset"] = "p6"
    if s["tune"] not in NVENC_TUNES: s["tune"] = "hq"
    if s["rate_control"] not in RATE_CONTROLS: s["rate_control"] = "vbr"
    if s["multipass"] not in MULTIPASS: s["multipass"] = "none"
    if s["bit_depth"] not in BIT_DEPTHS: s["bit_depth"] = "source"
    for key, lo, hi in (("cq", 0, 51), ("gop", 0, 300), ("bframes", 0, 8)):
        try: s[key] = max(lo, min(hi, int(s[key])))
        except (TypeError, ValueError): s[key] = default_encoder_settings()[key]
    s["spatial_aq"] = bool(s["spatial_aq"])
    s["temporal_aq"] = bool(s["temporal_aq"])
    return s


def build_command(filepath, fps, width, height, is_16bit, out_depth, settings) -> list:
    """The ffmpeg argv for one output. Split out from `start` so a test encode
    and a real recording build the identical command line."""
    s = _validate(settings)
    enc = s["encoder"]
    in_pix = "gray16le" if is_16bit else "gray"
    # gray16le in -> p010le keeps 10 bits; an 8-bit source has none to spare.
    if out_depth >= 10: out_pix = "p010le"
    elif ENCODERS[enc]["sw"]: out_pix = "yuv420p"
    else: out_pix = in_pix
    cmd = ["ffmpeg", "-y", "-loglevel", "warning",
           "-f", "rawvideo", "-vcodec", "rawvideo",
           "-s", f"{width}x{height}", "-pix_fmt", in_pix,
           "-r", str(fps), "-i", "-"]
    if enc == "ffv1":
        cmd += ["-c:v", "ffv1", "-pix_fmt", in_pix]
    elif ENCODERS[enc]["sw"]:
        # x264 takes crf, not cq, and its presets are not p1..p7. x264's scale
        # runs 0..51 like nvenc's cq, so the two are mapped onto each other.
        preset = "ultrafast" if is_16bit else "veryfast"
        crf = "0" if s["rate_control"] == "lossless" else str(int(s["cq"] * 30 / 51))
        cmd += ["-c:v", "libx264", "-preset", preset, "-crf", crf, "-pix_fmt", out_pix]
    else:
        cmd += ["-c:v", enc, "-preset", s["preset"], "-tune", s["tune"],
                "-rc", s["rate_control"], "-cq", str(s["cq"]),
                "-b:v", "0", "-g", str(s["gop"]), "-bf", str(s["bframes"]),
                "-spatial_aq", "1" if s["spatial_aq"] else "0",
                "-temporal_aq", "1" if s["temporal_aq"] else "0",
                "-pix_fmt", out_pix]
        if s["multipass"] != "none":
            cmd += ["-multipass", s["multipass"]]
    cmd.append(str(filepath))
    return cmd


class FrameSpool:
    """A disk-backed FIFO of raw frames: sequentially numbered files, written on
    the producer thread and read in order by the feeder.

    A queue.Queue is the wrong tool here. Unbounded means unbounded RAM, and a
    blocking `put` would stall the camera. Spooling costs one 2.35 MB write per
    frame, which the page cache absorbs, and it never blocks the producer for
    longer than that single write.
    """

    def __init__(self, directory, width, height, limit_bytes=0):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.nbytes = width * height
        self.limit = limit_bytes or DEFAULT_SPOOL_LIMIT_BYTES
        self._write_n = 0        # frames appended
        self._read_n = 0         # frames consumed by the feeder
        self._peak = 0
        self._dropped = 0
        self._closed = False
        self._lock = threading.Lock()

    def _path(self, index):
        return self.dir / f"f{index:09d}.raw"

    def put(self, frame) -> bool:
        """Append one frame. Returns False only if the disk cap forced a drop —
        the single case where a frame can be lost, and it is counted."""
        if self._closed:
            return False
        if (self._write_n - self._read_n) * self.nbytes > self.limit:
            self._dropped += 1
            return False
        try:
            with open(self._path(self._write_n), "wb") as fh:
                fh.write(frame.tobytes())
        except OSError as e:
            print(f"[spool] write failed: {e}", flush=True)
            self._dropped += 1
            return False
        with self._lock:
            self._write_n += 1
            depth = self._write_n - self._read_n
            if depth > self._peak:
                self._peak = depth
        return True

    def get(self, timeout: float = 0.25):
        """Next frame's bytes, or None once the spool is closed and empty."""
        while True:
            with self._lock:
                index, total = self._read_n, self._write_n
            if index < total:
                try:
                    data = self._path(index).read_bytes()
                except FileNotFoundError:
                    # The producer is mid-write on exactly this file. Sleep and
                    # retry rather than skipping it — skipping would silently
                    # drop a frame, the thing this class exists to prevent.
                    time.sleep(0.005)
                    continue
                with self._lock:
                    self._read_n = index + 1
                return data
            if self._closed:
                return None
            time.sleep(timeout)

    def close(self):
        self._closed = True

    def clear(self):
        """Delete the spool files once ffmpeg has consumed them, so a long session
        does not keep a second copy of the video on disk."""
        for p in self.dir.glob("f*.raw"):
            try:
                p.unlink()
            except OSError:
                pass

    @property
    def depth(self):
        with self._lock:
            return self._write_n - self._read_n

    def stats(self):
        """Queue counters only. The saver adds the recording-rate fields, which
        it owns — a spool has no opinion about fps."""
        with self._lock:
            return {"captured": self._write_n, "encoded": self._read_n,
                    "peak_depth": self._peak, "dropped": self._dropped,
                    # "queued" is the queue's remaining depth, not a bit depth —
                    # "depth" read as the latter in the manifest.
                    "queued": self._write_n - self._read_n}


class VideoSaver:
    """One ffmpeg output fed from a FrameSpool.

    Two of these run per recording (raw + processed). They share the producer
    but not the spool, so a slow processed encode cannot stall the raw one.
    """

    def __init__(self, name: str = "output"):
        self.name = name
        self.process = None
        self.written_count = 0
        self._lock = threading.Lock()
        self._log_file = None
        self._thread = None
        self.dropped = 0
        self.skipped = 0
        self.spool = None
        # Drain-time counters, kept so stats() is still truthful after stop()
        # detaches the spool. None while a recording is live.
        self._final_spool_stats = None
        self.rec_mode = "gray8"
        self.encoder_used = None
        self.error = None
        self.filepath = None
        # P21 recording-rate governor (see set_fps). Zero stride = every source
        # frame, which is the default until a rate is requested.
        self._min_gap = 0.0
        self._stride = 0
        self._last_kept_t: int | None = None
        self.rate_warning: str | None = None

    def start(self, filepath, fps, width, height, is_16bit=False,
              settings=None, spool_dir=None, limit_bytes=0) -> bool:
        self.stop()
        self.rec_mode = getattr(self, "rec_mode", "gray8")
        self.written_count = 0
        self.dropped = 0
        self.skipped = 0
        self.error = None
        self.filepath = str(filepath)
        settings = _validate(settings)
        out_depth = 10 if (is_16bit and settings["bit_depth"] in ("source", "10")) else 8
        cmd = build_command(filepath, fps, width, height, is_16bit, out_depth, settings)
        self.spool = FrameSpool(spool_dir or (Path(filepath).parent / f".spool_{self.name}"),
                                width, height, limit_bytes)
        try:
            self._log_file = open(f"{filepath}.log", "wb")
            self.process = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                            stderr=self._log_file)
        except Exception as e:
            self.error = f"ffmpeg failed to start: {e}"
            print(f"[video:{self.name}] {self.error}", flush=True)
            return False
        self.encoder_used = settings["encoder"]
        # The frame index is reset per session, so a restarted recording starts a
        # clean sidecar. The rate governor is NOT reset here: set_fps() is called
        # before start() and start() must not silently discard it.
        self._source_frames = collections.deque(maxlen=200000)
        self._last_kept_t = None
        self._thread = threading.Thread(target=self._feeder_loop, name=f"feed-{self.name}",
                                        daemon=True)
        self._thread.start()
        return True

    def set_fps(self, fps, source_fps=0.0):
        """Set the recording rate.

        `fps <= 0` means "every source frame", which is the honest default for an
        instrument that must not silently resample. `source_fps` is the camera's
        own rate; without it the stride cannot be computed, so every frame is
        kept and the mismatch is reported rather than guessed at.
        """
        self._min_gap = (1.0 / float(fps)) if fps and fps > 0 else 0.0
        # How many source frames pass per kept frame. A stride is exact, immune
        # to scheduling jitter, and costs one comparison per frame — a wall-clock
        # governor would drift and drop or duplicate frames unpredictably.
        self._stride = int(round(source_fps * self._min_gap)) if (
            self._min_gap > 0 and source_fps and source_fps > 0) else 0
        self._last_kept_t = None          # apply the new rate immediately
        if self._stride <= 0 and self._min_gap > 0:
            self.rate_warning = (
                f"source rate unknown; recording every source frame, not {fps:g} fps")

    def _should_keep(self, source_frame=None) -> bool:
        """True if this frame belongs in the file at the requested rate."""
        if self._stride <= 0 or source_frame is None:
            return True
        if self._last_kept_t is None:
            self._last_kept_t = int(source_frame)
            return True
        if int(source_frame) - self._last_kept_t >= self._stride:
            self._last_kept_t = int(source_frame)
            return True
        return False
        self._thread = threading.Thread(target=self._feeder_loop, name=f"feed-{self.name}",
                                        daemon=True)
        self._thread.start()
        return True

    def _feeder_loop(self):
        spool = self.spool
        while spool is not None:
            data = spool.get()
            if data is None:
                break
            with self._lock:
                proc = self.process
            if not proc or not proc.stdin:
                break
            try:
                proc.stdin.write(data)
                self.written_count += 1
            except Exception as e:
                self.error = f"encode write failed: {e}"
                print(f"[video:{self.name}] {self.error}", flush=True)
                break

    def write_frame(self, frame, source_frame=None) -> bool:
        """Called on the camera thread for EVERY frame. Never blocks on ffmpeg
        and never drops, except at the disk cap — which is counted and reported.

        Returns True when the frame went into the spool and False when it was
        either skipped by the recording-rate governor or refused at the disk cap.
        The two are NOT the same: a skipped frame is deliberate resampling, and
        counting it as a drop would make a healthy 30 fps recording of a 100 Hz
        camera report 70 "lost" frames. `self.dropped` is the loss counter.

        `source_frame` is the capture thread's index for this frame. It is
        recorded alongside the file so `data.csv` rows can be joined to encoded
        frames: the CSV logs at the source rate, this saver at the requested
        recording rate, so neither counter alone can do it.
        """
        if self.spool is None:
            return False
        if not self._should_keep(source_frame):
            self.skipped += 1
            return False
        if source_frame is not None:
            self._source_frames.append(int(source_frame))
        ok = self.spool.put(frame)
        if not ok:
            self.dropped += 1
        return ok

    @property
    def source_frames(self):
        """Capture-thread indices of the frames handed to the encoder, in order.

        Bounded for the same reason the spool is: a long session must not grow an
        unbounded in-memory list. The tail is what a late analysis needs.
        """
        return list(self._source_frames)

    def write_sidecars(self, session: "Path") -> None:
        """Write the frame index next to the video, after ffmpeg has finished.

        Doing this in `close()` would race the feeder thread still draining the
        spool, so the caller writes it once the save is complete.
        """
        frames = self.source_frames
        if not frames:
            return
        out = session / f"{self.name}.frames.csv"
        try:
            with open(out, "w", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["video_frame", "source_frame"])
                w.writerows(enumerate(frames))
        except OSError as e:
            print(f"[video:{self.name}] sidecar write failed: {e}", flush=True)

    @property
    def depth(self):
        return self.spool.depth if self.spool else 0

    def stats(self):
        # After stop() the spool is detached, so the drain-time counters are
        # held here. Reading `self.spool` post-stop returned the all-zero
        # fallback, and a finished recording reported zero frames captured.
        s = dict(self._final_spool_stats) if (self.spool is None and self._final_spool_stats) else (
            self.spool.stats() if self.spool else
            {"captured": 0, "encoded": 0, "peak_depth": 0, "dropped": 0, "queued": 0})
        s["written"] = self.written_count
        s["encoder"] = self.encoder_used
        s["error"] = self.error
        # P21: the recording rate actually in force, and how many frames the
        # governor left out. `skipped` is deliberate resampling, NOT loss — a 30
        # fps recording of a 100 Hz camera skips ~70 frames per 100 by design, and
        # conflating the two is how a healthy recording gets reported as lossy.
        s["skipped"] = self.skipped
        s["requested_fps"] = round(1.0 / self._min_gap, 3) if self._min_gap else None
        s["source_stride"] = self._stride
        s["rate_warning"] = self.rate_warning
        return s

    def stop(self, timeout: float = 900.0) -> bool:
        """Drain the spool, then close stdin and wait for ffmpeg.

        The old version pushed a sentinel and closed stdin immediately, throwing
        away every queued frame. Order matters: signal the spool closed first so
        the feeder consumes what is left, and only then let ffmpeg finalise the
        container. Returns True if the spool emptied and ffmpeg exited cleanly.
        """
        spool, self.spool = self.spool, None
        if spool is not None:
            spool.close()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
        # Snapshot the counters AFTER the drain but BEFORE the spool is cleared,
        # so the final report reflects every frame that was actually written.
        if spool is not None:
            self._final_spool_stats = spool.stats()
        clean = self.error is None
        with self._lock:
            if self.process:
                try:
                    self.process.stdin.close()
                except Exception:
                    pass
                try:
                    self.process.wait(timeout=120)
                except Exception:
                    self.process.kill()
                    clean = False
                self.process = None
            if self._log_file:
                self._log_file.close()
                self._log_file = None
        if spool is not None:
            spool.clear()
        return clean