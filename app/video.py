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
from collections import deque
from pathlib import Path

# Backstop against a runaway session filling the disk. Recording is expected to
# be lossless, so this is deliberately generous and reports rather than truncates.
DEFAULT_SPOOL_LIMIT_BYTES = 20 * 1024 ** 3

# PHASE 3: the RAM ring's depth cap. 512 frames is ~1.2 s of 434 fps, which is
# far more jitter absorption than the encoders need (both drain faster than the
# camera fills them), and it caps a runaway session at 418 MB of gray or 1.25 GB
# of BGR. The BYTE limit above still applies and binds first for the larger
# payloads; this is the backstop against a producer of tiny frames.
DEFAULT_RING_MAX_FRAMES = 512

# Which spool VideoSaver.start picks. "ram" is the default; "disk" remains
# selectable so the two can be compared on the same live session, which is the
# only way to confirm the disk really was the bottleneck rather than assuming it.
SPOOL_BACKENDS = ("ram", "disk")

# PHASE 3: the LOSSLESS codecs raw.mkv may be written with. Both are verified
# bit-exact by decoding and comparing every byte against the source frames
# (tools/codec_bench.py); neither is ever allowed to become lossy. Measured on
# real camera frames at 1936x442, under pipeline load:
#
#   ffv1              452-487 fps
#   libx264_lossless  694 fps      (x264 -qp 0, preset ultrafast)
#
# There is no third option that is both lossless and fast here: h264_nvenc and
# hevc_nvenc both reject a grayscale input in lossless mode, and libx264rgb is
# slower than FFV1 while producing a much larger file.
RAW_CODECS = ("ffv1", "libx264_lossless")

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
    """The default encoder settings for processed.mkv.

    Option B: with processed.mkv sampled at 30 fps (operator visual reference),
    we can use a higher-quality preset and lower CQ for crisp droplet contours
    and clean overlay labels at virtually zero CPU load.
    """
    return {
        "encoder": "hevc_nvenc", "preset": "p4", "tune": "hq",
        "rate_control": "vbr", "cq": 15, "gop": 30, "bframes": 0,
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
    if s["preset"] not in NVENC_PRESETS: s["preset"] = "p1"
    if s["tune"] not in NVENC_TUNES: s["tune"] = "ll"
    if s["rate_control"] not in RATE_CONTROLS: s["rate_control"] = "vbr"
    if s["multipass"] not in MULTIPASS: s["multipass"] = "none"
    if s["bit_depth"] not in BIT_DEPTHS: s["bit_depth"] = "source"
    for key, lo, hi in (("cq", 0, 51), ("gop", 0, 300), ("bframes", 0, 8)):
        try: s[key] = max(lo, min(hi, int(s[key])))
        except (TypeError, ValueError): s[key] = default_encoder_settings()[key]
    s["spatial_aq"] = bool(s["spatial_aq"])
    s["temporal_aq"] = bool(s["temporal_aq"])
    return s


_FFMPEG_CACHE = {}  # keyed by the PATH seen, so a later PATH change re-probes


def ffmpeg_exe(refresh: bool = False):
    """The ffmpeg binary that ACTUALLY RUNS here, or None.

    `shutil.which("ffmpeg")` only proves a name resolves to a file. On Windows the
    real server was resolving the WinGet ffmpeg successfully and still failing to
    launch it: the child exited 0xC0000135 (STATUS_DLL_NOT_FOUND), which left every
    recording with zero encoded frames. So each candidate is validated by actually
    running `ffmpeg -version` and keeping the first that exits 0.

    Resolution order, most explicit first:
      1. $MALDI_FFMPEG      - an operator escape hatch for a known-good build
      2. the cached winner   - re-probed if PATH changed underneath us
      3. every ffmpeg on PATH, in order, each executed

    Returns the absolute path, or None if nothing on this machine can start.
    """
    import os as _os, shutil as _sh, subprocess as _sp
    path_key = _os.environ.get("PATH", "")
    if not refresh and _FFMPEG_CACHE.get("key") == path_key:
        return _FFMPEG_CACHE.get("exe")

    candidates = []
    override = _os.environ.get("MALDI_FFMPEG")
    if override:
        candidates.append(override)
    which = _sh.which("ffmpeg")
    if which:
        candidates.append(which)
    # Also sweep PATH by hand: which() honours PATHEXT and an odd PATH entry, and
    # the failing server case is precisely where those two disagreed.
    for d in path_key.split(_os.pathsep):
        if d:
            c = _os.path.join(d, "ffmpeg.exe" if _os.name == "nt" else "ffmpeg")
            if c not in candidates:
                candidates.append(c)

    for cand in candidates:
        try:
            r = _sp.run([cand, "-hide_banner", "-version"],
                        capture_output=True, timeout=15)
            if r.returncode == 0:
                _FFMPEG_CACHE.update(key=path_key, exe=cand)
                return cand
            print(f"[video] ffmpeg candidate rejected: {cand} "
                  f"(exit {r.returncode})", flush=True)
        except Exception as e:
            print(f"[video] ffmpeg candidate unusable: {cand} ({e})", flush=True)
    _FFMPEG_CACHE.update(key=path_key, exe=None)
    return None


def output_pix_fmt(enc: str, in_pix: str, out_depth: int) -> str:
    """The pixel format ffmpeg will ACTUALLY write, which is not always what we
    asked for.

    Split out of build_command so the manifest reports the real output format
    instead of echoing the input. Cases where they differ, all verified with
    ffprobe against real recordings:
      - nvenc + gray: NVENC has no single-plane gray and silently writes **gbrp**
        (recordings/test_20260930-191133/processed.mkv reports `hevc,gbrp`).
      - sw encoders: yuv420p, i.e. chroma subsampled.
      - colour input: 4:2:0 would throw away half the horizontal and vertical
        colour resolution, which for a thin coloured overlay line means a line
        one pixel wide changes hue between neighbours. P7J uses **yuv444p** for
        every non-ffv1 colour output so the overlays survive intact. It is a
        larger file than 420p and a wider decode surface; on this instrument the
        processed view is a human-facing picture, so fidelity wins.
    """
    if out_depth >= 10:
        return "p010le"                     # gray16le in -> keeps 10 bits
    if enc in ("ffv1", "libx264_lossless"):
        return in_pix                      # both keep the plane layout verbatim
    if ENCODERS[enc]["sw"]:
        return "yuv420p" if in_pix != "bgr0" else "yuv444p"
    return "gbrp" if in_pix == "gray" else in_pix


def is_lossless(enc: str, rate_control: str, src_16bit: bool, out_depth: int) -> bool:
    """True only when the file is a BIT-EXACT copy of what the camera sent.

    Three independent ways to lose data, all of which used to be reported as a
    single misleading `lossless: true`:
      1. a lossy codec (hevc_nvenc / h264_nvenc at any cq, libx264 at crf > 0);
      2. bit depth truncated (a 12/16-bit source written as 8-bit);
      3. chroma subsampling -- sw encoders emit yuv420p, which throws away half
         the horizontal and vertical colour resolution. For a grayscale camera
         that is still invisible, but it is NOT bit-exact, so it does not count.
    FFV1 with bit_depth "source" is the only configuration here that qualifies,
    which is exactly why raw.mkv is pinned to it.
    """
    if src_16bit and out_depth < 10:
        return False
    if enc in ("ffv1", "libx264_lossless"):
        # Both are bit-exact for the plane layout they are handed, which is why
        # raw.mkv may use either. The libx264 path is verified by decoding and
        # comparing bytes in tools/codec_bench.py, not by trusting the flag.
        return True
    if rate_control == "lossless":
        # x264 maps crf 0 to lossless; nvenc accepts -rc lossless. Both still
        # subsample to yuv420p for 8-bit sw output, so only the codec is exact.
        return out_depth >= 10 or not ENCODERS[enc]["sw"]
    return False


_ENC_CAPS: dict = {}


def encoder_caps(enc: str):
    """The private options `enc` accepts in THIS ffmpeg, and their named values.

    NVENC's option set differs between ffmpeg builds: older ones know only
    `-spatial-aq` (no `-spatial_aq`) and predate the p1..p7 presets, `-tune`
    and `-multipass`. One unknown option name makes ffmpeg refuse the whole
    command line ("Unrecognized option 'spatial_aq'"), so the command is built
    from what the binary says it has. Returns None when the help cannot be read,
    and the caller then builds the full command as before.
    """
    import re
    exe = ffmpeg_exe()
    if not exe:
        return None
    key = (exe, enc)
    if key not in _ENC_CAPS:
        caps = None
        try:
            r = subprocess.run([exe, "-hide_banner", "-h", f"encoder={enc}"],
                               capture_output=True, text=True, timeout=15)
            out = r.stdout + r.stderr
            if r.returncode == 0 and "AVOptions" in out:
                caps = {"options": set(), "values": {}}
                opt = None
                for line in out.splitlines():
                    m = re.match(r"^  -(\S+)\s", line)
                    if m:
                        opt = m.group(1)
                        caps["options"].add(opt)
                        caps["values"].setdefault(opt, set())
                        continue
                    m = re.match(r"^ {4,}(\S+)\s", line)
                    if m and opt:
                        caps["values"][opt].add(m.group(1))
        except Exception:
            caps = None
        _ENC_CAPS[key] = caps
    return _ENC_CAPS[key]


# p1..p7 arrived with NVENC SDK 10 (ffmpeg 4.3); older builds take the legacy names.
_LEGACY_PRESET = {"p1": "fast", "p2": "fast", "p3": "fast", "p4": "medium",
                  "p5": "slow", "p6": "slow", "p7": "slow"}


def nvenc_args(enc: str, s: dict) -> list:
    """The NVENC-specific arguments for settings `s`, limited to what this
    ffmpeg's `enc` accepts (see encoder_caps). An option the build lacks is
    left at the encoder default rather than passed and fatal."""
    caps = encoder_caps(enc)

    def has(opt):
        return caps is None or opt in caps["options"]

    def takes(opt, val):
        # An option whose values are not named (numeric) accepts any value.
        return caps is None or (opt in caps["options"] and
                                (not caps["values"].get(opt) or
                                 val in caps["values"][opt]))

    args = []
    preset = s["preset"]
    if not takes("preset", preset):
        preset = _LEGACY_PRESET.get(preset, "medium")
    if takes("preset", preset):
        args += ["-preset", preset]
    if takes("tune", s["tune"]):
        args += ["-tune", s["tune"]]
    if takes("rc", s["rate_control"]):
        args += ["-rc", s["rate_control"]]
    if has("cq"):
        args += ["-cq", str(s["cq"])]
    for name, on in (("spatial", s["spatial_aq"]), ("temporal", s["temporal_aq"])):
        # The hyphenated spelling is the one every NVENC-capable build has.
        spelling = next((o for o in (f"{name}-aq", f"{name}_aq") if has(o)), None)
        if spelling:
            args += [f"-{spelling}", "1" if on else "0"]
    if s["multipass"] != "none" and takes("multipass", s["multipass"]):
        args += ["-multipass", s["multipass"]]
    return args


def build_command(filepath, fps, width, height, is_16bit, out_depth, settings,
                  rec_mode="gray8", raw_codec="ffv1") -> list:
    """The ffmpeg argv for one output. Split out from `start` so a test encode
    and a real recording build the identical command line.

    `raw_codec` selects the LOSSLESS codec for the science copy. It is a
    parameter rather than a constant because measured on this machine, at
    1936x442 on real camera frames under pipeline load and verified bit-exact
    by decoding and comparing every byte:

        ffv1 level 3, auto threads    452-487 fps    LOSSLESS
        ffv1 level 3, threads=4       256-275 fps    LOSSLESS
        ffv1 level 3, threads=1        87-94 fps    LOSSLESS
        libx264 -qp 0 ultrafast        694 fps       LOSSLESS
        h264_nvenc -rc lossless        unavailable (rejects gray)
        hevc_nvenc -rc lossless        unavailable (rejects gray)

    FFV1 is kept as the default because it is the format this project has
    always written and it is unambiguously lossless for arbitrary bit depth.
    libx264 -qp 0 is bit-exact for 8-bit gray and is the fallback when FFV1
    cannot keep up; `lossless()` treats both as lossless, and the manifest
    records which was actually used.
    """
    s = _validate(settings)
    enc = s["encoder"]
    if raw_codec == "libx264_lossless":
        enc = "libx264_lossless"
    # P7J: the input format follows the payload. This MUST be `bgr24`, not
    # `bgr0`: bgr0 is 4 bytes per pixel because it pads each pixel to an
    # alignment, while an OpenCV BGR array and the spool below are tightly packed
    # at 3. Asking ffmpeg for bgr0 made it consume 1936*1216*4 bytes per frame
    # out of a 1936*1216*3 stream, so every frame after the first was read at the
    # wrong stride. The file still decoded, the frame count still matched, and
    # nothing anywhere reported an error -- the picture was a tiled mosaic of
    # interleaved scanlines. It is only visible by looking at a frame.
    colour = rec_mode == "bgr24"
    in_pix = input_pix_fmt(rec_mode, is_16bit)
    # The REQUESTED output format. gray16le in -> p010le keeps 10 bits; an 8-bit
    # source has none to spare. Colour goes to yuv444p rather than the sw default
    # of yuv420p, because 4:2:0 halves both colour axes and a one-pixel overlay
    # line would change hue along its length. output_pix_fmt() is the
    # reporting-side function; this is what we ask for.
    if out_depth >= 10:
        out_pix = "p010le"
    elif enc in ("ffv1", "libx264_lossless"):
        # Both of these keep the plane layout verbatim, so gray in is gray out
        # and there is no chroma-subsampling question to answer.
        out_pix = in_pix
    elif ENCODERS[enc]["sw"]:
        out_pix = "yuv444p" if colour else "yuv420p"
    else:
        out_pix = in_pix
    exe = ffmpeg_exe() or "ffmpeg"
    cmd = [exe, "-y", "-loglevel", "warning",
           "-f", "rawvideo", "-vcodec", "rawvideo",
           "-s", f"{width}x{height}", "-pix_fmt", in_pix,
           "-r", str(fps), "-i", "-"]
    if enc == "ffv1":
        # -g 1: every frame a keyframe. FFV1's default GOP (12) carries each
        # slice's context state from the previous frame, so a player that skips
        # or drops one frame -- routine when a 400 fps file plays in real time,
        # or on a seek -- decodes the rest of the GOP as per-slice noise. The
        # file itself was intact; only its viewers were not. Measured here at
        # 1936x484: same encode speed, +0.2% size, and one lost packet corrupts
        # 0 later frames instead of 8.
        cmd += ["-c:v", "ffv1", "-g", "1", "-pix_fmt", in_pix]
    elif enc == "libx264_lossless":
        # qp 0 is x264's lossless setting -- not crf 0, and not "visually
        # lossless". Verified bit-exact against the source frames in
        # tools/codec_bench.py. ultrafast because the encoder has to outrun a
        # 434 fps camera, and at qp 0 there is no rate/distortion tradeoff for a
        # slower preset to buy.
        cmd += ["-c:v", "libx264", "-qp", "0", "-preset", "ultrafast",
                "-pix_fmt", in_pix]
    elif ENCODERS[enc]["sw"]:
        # x264 takes crf, not cq, and its presets are not p1..p7. At 30 fps
        # visual recording we can use medium/crf 16 for sharp overlay text.
        preset = "ultrafast" if is_16bit else "medium"
        crf = "0" if s["rate_control"] == "lossless" else str(min(16, int(s["cq"] * 30 / 51)))
        cmd += ["-c:v", "libx264", "-preset", preset, "-crf", crf, "-pix_fmt", out_pix]
    else:
        cmd += ["-c:v", enc] + nvenc_args(enc, s) + [
                "-b:v", "0", "-g", str(s["gop"]), "-bf", str(s["bframes"]),
                "-pix_fmt", out_pix]
    cmd.append(str(filepath))
    return cmd


# Bytes per pixel for each payload mode a saver can be fed. The spool stride is
# derived from this and nothing else, so "8-bit raw at 12-bit" and "BGR through a
# gray-strided spool" are both unrepresentable rather than silently wrong.
_CHANNELS = {"gray8": 1, "gray16": 2, "bgr24": 3}

# Bytes ffmpeg consumes per frame for a given input pixel format. This is the
# ONLY thing that has to agree with the spool stride, and it did not: the spool
# counted 3 bytes per pixel for BGR while ffmpeg was told bgr0 and consumed 4.
# Nothing compared them, so the stream was silently mis-framed. ffmpeg_read_bytes
# and frame_bytes are asserted to agree in tools/phase7j_colour_check.py.
_FFMPEG_BYTES = {"gray": 1, "gray16le": 2, "bgr24": 3, "bgr0": 4}


def input_pix_fmt(rec_mode: str, is_16bit: bool = False) -> str:
    """The pixel format fed to ffmpeg for a payload mode.

    P7J: this is deliberately `bgr24` rather than `bgr0`. OpenCV hands back a
    tightly packed 3-byte BGR array; `bgr0` is the padded 4-byte layout, so
    telling ffmpeg to read bgr0 made it consume 25% more per frame than the
    spool wrote and turned the recording into a tiled mosaic of interleaved
    scanlines -- with a correct frame count and no error anywhere.
    """
    if rec_mode == "bgr24":
        return "bgr24"
    return "gray16le" if is_16bit else "gray"


def frame_bytes(width: int, height: int, rec_mode: str) -> int:
    """Bytes per frame in the spool. Derived from the payload mode alone."""
    return width * height * _CHANNELS[rec_mode]


def ffmpeg_read_bytes(width: int, height: int, pix_fmt: str) -> int:
    """Bytes per frame ffmpeg will consume, from its own pixel format."""
    return width * height * _FFMPEG_BYTES[pix_fmt]


class FrameSpool:
    """A FIFO of raw frames, drained in order by the feeder.

    PHASE 3: this is the DISK implementation, kept because it is the fallback
    and because the checks exercise it directly. The default is now
    `RamSpool`, selected in `VideoSaver.start`. The measurements that motivate
    that, on this machine:

        disk sustained write   0.69 GB/s   (8 GB burst, past SLC cache)
        raw gray  @434 fps     0.69 GB/s round-trip  = 100% of the drive
        raw + BGR @434 fps     2.77 GB/s round-trip  = 4x over
        ffv1 encode            620 fps   (43% FASTER than the camera)
        hevc_nvenc encode      551 fps   (27% faster)

    The round-trip is the whole cost: this class writes each frame to disk and
    the feeder reads it back, so every frame touches the drive twice. The spool
    exists to absorb encoder JITTER, and at 434 fps the disk cannot absorb it
    without also being the bottleneck -- which is how
    recordings/400fps_test_20261001-180359 ended up refusing 14257 of 19243
    frames. Both encoders drain faster than the camera fills them, so the jitter
    buffer does not need to be a disk at all.

    P7I: this used to be one FILE PER FRAME, each opened, written and closed,
    then reopened by the feeder -- 1.353 ms/frame here, against 0.314 ms for a
    single appended file. That was 71% of the per-frame recording budget and the
    largest reason recording could not sustain the camera above ~166 fps. It is
    now ONE growing file with a persistent handle on each side: frame i lives at
    byte offset i * nbytes, so the feeder seeks instead of opening.

    The durability guarantee is unchanged: a frame counts as written only after
    its bytes are on the file, and the feeder never returns a frame whose write
    has not completed. A frame whose size disagrees with the stride is refused
    loudly, because writing it would shift every frame after it.

    A queue.Queue is the wrong tool here. Unbounded means unbounded RAM, and a
    blocking `put` would stall the camera. The spool is the sustained buffer:
    the encoder may take arbitrarily long, and nothing is lost for it.
    """

    def __init__(self, directory, frame_bytes, limit_bytes=0):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        # P7I: the stride is now PASSED IN, in bytes, rather than derived here
        # from width*height. Deriving it was the source of two separate bugs: it
        # ignored bit depth (correct for 8-bit, exactly half the truth for
        # 12-bit), and it had no way to express a three-channel BGR frame. The
        # caller owns the payload format, so the caller states its size. A wrong
        # stride is no longer merely wrong, it is unrepresentable.
        self.nbytes = int(frame_bytes)
        self.limit = limit_bytes or DEFAULT_SPOOL_LIMIT_BYTES
        self._write_n = 0        # frames appended
        self._read_n = 0         # frames consumed by the feeder
        self._peak = 0
        self._dropped = 0
        self._closed = False
        self._lock = threading.Lock()
        self.path = self.dir / "spool.raw"
        # P7I: ONE growing file with persistent handles on both sides, not one
        # file per frame. buffering=0 so a write goes straight to the OS with no
        # user-space buffering to wait on, which is the entire point for a buffer
        # whose job is to absorb an encoder that has fallen behind.
        self._wh = open(self.path, "ab", buffering=0)
        self._rh = open(self.path, "rb", buffering=0)
        # P7I: a frame whose size disagrees with the stride would shift every
        # later frame, so it is refused loudly rather than written. Silent
        # misalignment is what made the depth bug above take this long to find.
        self._size_mismatches = 0

    def _frame_offset(self, index) -> int:
        """Byte offset of frame `index` in the single spool file."""
        return index * self.nbytes

    def put(self, frame) -> bool:
        """Append one frame. Returns False only if the disk cap forced a drop —
        the single case where a frame can be lost, and it is counted."""
        if self._closed:
            return False
        if (self._write_n - self._read_n) * self.nbytes > self.limit:
            self._dropped += 1
            return False
        try:
            # P7I: a frame whose size disagrees with the stride would shift every
            # later frame, so it is refused loudly rather than written. Silent
            # misalignment is what made the depth bug above so hard to find.
            n = getattr(frame, "nbytes", None)
            if n is not None and int(n) != self.nbytes:
                self._size_mismatches += 1
                print(f"[spool] REFUSING a {n}-byte frame into a {self.nbytes}-byte "
                      f"stride; the stream would desynchronise here", flush=True)
                with self._lock:
                    self._dropped += 1
                return False
            # write() takes the buffer directly, so frame.tobytes() -- a full
            # 1-2 MB copy on every single frame -- is not needed.
            self._wh.write(memoryview(frame).cast("B"))
        except (OSError, TypeError, ValueError) as e:
            print(f"[spool] write failed: {e}", flush=True)
            with self._lock:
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
                    self._rh.seek(self._frame_offset(index))
                    data = self._rh.read(self.nbytes)
                except OSError:
                    time.sleep(0.005)
                    continue
                if len(data) < self.nbytes:
                    # A short read means this frame's bytes are not all on disk
                    # yet. Wait rather than skipping it: skipping would silently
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
        """Release the spool file once ffmpeg has consumed it, so a long session
        does not keep a second copy of the video on disk."""
        for h in (self._wh, self._rh):
            try:
                h.close()
            except OSError:
                pass
        try:
            self.path.unlink()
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
                    # P7I: frames refused because their size disagreed with the
                    # spool stride. This must be 0; anything else means the
                    # stream was being misframed and the file is not trustworthy.
                    "size_mismatch": self._size_mismatches,
                    # "queued" is the queue's remaining depth, not a bit depth —
                    # "depth" read as the latter in the manifest.
                    "queued": self._write_n - self._read_n}


class RamSpool:
    """An in-RAM FIFO of raw frames, drained in order by the feeder.

    PHASE 3, and the reason this exists. `FrameSpool` writes every frame to disk
    and reads it back, so at 434 fps the round-trip alone needs 0.69 GB/s for the
    raw gray feed and 2.77 GB/s for both feeds together -- against a measured
    0.69 GB/s sustained write. The disk was not a buffer here, it was the
    bottleneck: the raw feed filled its 4 GB bound 11.5 s into a 93 s session
    and refused 14257 of 19243 frames.

    The spool's actual job is narrower than that. It exists so a hiccup in
    ffmpeg -- one slow frame, one GC pause -- does not propagate a stall back
    into the capture thread and start refusing frames. That is JITTER
    absorption, and it needs on the order of a hundred frames. Measured in-RAM:
    0.134 ms per raw gray copy (6% of the 2.30 ms budget at 434 fps) and
    0.814 ms per BGR copy (35%), at 6.1 and 3.0 TB/s.

    Deliberately NOT an unbounded buffer, and not a place to park a session. The
    bound is in BYTES and a frame is refused when it is reached, counted, and
    surfaced -- the same honest semantics as the feed refusals Phase 1 made
    visible. The difference from the disk spool is what happens on a SUSTAINED
    encoder stall: here it is refused immediately. With ffv1 running 43% faster
    than the camera that is not reachable in normal operation, and
    `spool_backend` exists so it can be compared against the disk spool.

    Same interface as FrameSpool, so `VideoSaver` does not care which it gets.
    """

    def __init__(self, directory, frame_bytes, limit_bytes=0, max_frames=None):
        self.dir = Path(directory)
        self.frame_bytes = int(frame_bytes)
        # Bounded in bytes, like the disk spool, because bytes is the quantity
        # actually comparable between a 0.82 MB gray frame and a 2.45 MB BGR
        # one. A frame-count bound would be a RAM bound in disguise: the same
        # 512 frames is 418 MB of gray or 1.25 GB of BGR.
        self.limit = int(limit_bytes or 0) or DEFAULT_SPOOL_LIMIT_BYTES
        self.max_frames = int(max_frames or DEFAULT_RING_MAX_FRAMES)
        self._buf: deque = deque()
        self._bytes = 0
        self._n_in = 0          # frames accepted; see stats()
        self._n_out = 0         # frames handed to the feeder
        self._peak = 0
        self._dropped = 0
        self._size_mismatches = 0
        self._closed = False
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        # No file is created. `path` exists so a caller that reports the spool's
        # location keeps working, and `clear()` has nothing to unlink.
        self.path = None

    def put(self, frame) -> bool:
        """Append one frame. Returns False only at the bound, which is counted.

        Deliberately does NOT block. A blocking put would stall the recording
        thread and stop it draining the feeds, which is strictly worse than
        refusing one frame and saying so.
        """
        if self._closed:
            return False
        # A frame whose size disagrees with the stride would shift every later
        # frame, so it is refused loudly rather than written. Silent
        # misalignment is what made the old depth bug so hard to find.
        n = getattr(frame, "nbytes", None)
        if n is not None and int(n) != self.frame_bytes:
            with self._lock:
                self._size_mismatches += 1
                self._dropped += 1
            print(f"[spool] REFUSING a {n}-byte frame into a {self.frame_bytes}-byte "
                  "stride; the stream would desynchronise here", flush=True)
            return False
        with self._cv:
            if (len(self._buf) + 1) * self.frame_bytes > self.limit \
                    or len(self._buf) >= self.max_frames:
                self._dropped += 1
                return False
            # memoryview().cast("B") is a view, not a copy, so `put` costs a
            # pointer store. The copy happens in `get`, once, on the feeder
            # thread -- which keeps the expensive work off the recording thread
            # that is already competing with the capture thread for the GIL.
            self._buf.append(memoryview(frame).cast("B"))
            self._bytes += self.frame_bytes
            self._n_in += 1
            depth = len(self._buf)
            if depth > self._peak:
                self._peak = depth
            self._cv.notify()
        return True

    def get(self, timeout: float = 0.25):
        """Next frame's bytes, or None ONLY once closed and empty.

        This BLOCKS until a frame is available, exactly as FrameSpool.get() does.
        That is not a nicety, it is the contract: `_feeder_loop` treats a None
        return as "the spool is closed, stop feeding" and exits permanently.

        An earlier version of this method returned None whenever `timeout`
        elapsed with an empty buffer. The raw saver's feeder called it before
        the first frame arrived, got None, and exited -- after writing exactly
        one frame. raw.mkv then sat at 0 MB forever while every status counter
        said frames were being captured, and the encoder looked "slow" when it
        had in fact never been fed a second frame. The disk spool has always
        looped until data or close; this must too.

        The wait is sliced so `close()` stays responsive, but a timeout alone
        never ends it.
        """
        with self._cv:
            while not self._buf:
                if self._closed:
                    return None
                # No deadline: an empty ring is a normal transient state, not
                # end-of-stream. Only close() ends it.
                self._cv.wait(timeout)
            data = bytes(self._buf.popleft())
            self._bytes -= self.frame_bytes
            self._n_out += 1
            return data

    def close(self):
        with self._cv:
            self._closed = True
            self._cv.notify_all()

    def clear(self):
        """Release the buffer. Nothing is on disk, so there is nothing to unlink."""
        with self._cv:
            self._buf.clear()
            self._bytes = 0

    @property
    def depth(self):
        with self._lock:
            return len(self._buf)

    def stats(self):
        with self._lock:
            return {"captured": self._n_in, "encoded": self._n_out,
                    "peak_depth": self._peak, "dropped": self._dropped,
                    "size_mismatch": self._size_mismatches,
                    "queued": len(self._buf), "backend": "ram"}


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
        self.spool_backend = "ram"
        self.rec_mode = "gray8"
        self.encoder_used = None
        self.pix_fmt_used = None
        self.lossless = None
        self.error = None
        self.filepath = None
        # P7H: the requested rate is the CONTAINER's playback rate only. There is
        # no rate governor -- every captured frame is encoded (see set_fps).
        self._min_gap = 0.0
        self._stride = 0
        self._last_kept_t: int | None = None
        self.rate_warning: str | None = None
        # Optional callable applied to each frame immediately before it enters the
        # spool. P7H: this exists so the ROI overlay is drawn on the RECORDING
        # thread rather than the filter thread, which is the whole point of moving
        # recording off that thread. It runs after any keep-decision and after the
        # depth conversion, so it is never paid on frames that will be discarded.
        self.transform = None

    def start(self, filepath, fps, width, height, is_16bit=False,
              settings=None, spool_dir=None, limit_bytes=0,
              spool_backend="ram", raw_codec="ffv1") -> bool:
        self.stop()
        self.rec_mode = getattr(self, "rec_mode", "gray8")
        self.written_count = 0
        self.dropped = 0
        self.skipped = 0
        self.error = None
        self.filepath = str(filepath)
        settings = _validate(settings)
        out_depth = 10 if (is_16bit and settings["bit_depth"] in ("source", "10")) else 8
        cmd = build_command(filepath, fps, width, height, is_16bit, out_depth,
                            settings, self.rec_mode, raw_codec=raw_codec)
        # P7J: the spool stride and the ffmpeg stride now come from the same
        # payload mode, and are CHECKED against each other rather than assumed
        # to agree. They silently did not, and that was the mosaic bug.
        fbytes = frame_bytes(width, height, self.rec_mode)
        expect = ffmpeg_read_bytes(width, height, input_pix_fmt(self.rec_mode,
                                                                is_16bit))
        if fbytes != expect:
            raise ValueError(
                f"spool stride {fbytes} does not match the ffmpeg stride "
                f"{expect} for mode {self.rec_mode!r} at {width}x{height}")
        self.spool_backend = (spool_backend if spool_backend in SPOOL_BACKENDS
                               else "ram")
        spool_cls = RamSpool if self.spool_backend == "ram" else FrameSpool
        self.spool = spool_cls(spool_dir or (Path(filepath).parent
                                             / f".spool_{self.name}"),
                               fbytes, limit_bytes)
        try:
            self._log_file = open(f"{filepath}.log", "wb")
            self.process = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                            stderr=self._log_file)
        except Exception as e:
            self.error = f"ffmpeg failed to start: {e}"
            print(f"[video:{self.name}] {self.error}", flush=True)
            return False
        # Popen returning is NOT proof ffmpeg is alive: on Windows a child whose
        # DLL dependencies cannot be resolved exits 0xC0000135 (STATUS_DLL_NOT_FOUND)
        # a few ms after spawn, and only then does the first pipe write fail with a
        # misleading Errno 22. Catching it here means a doomed recording is reported
        # as failed instead of completing with written: 0.
        time.sleep(0.05)
        rc = self.process.poll()
        if rc is not None:
            self.error = (f"ffmpeg exited immediately (code {rc}) -- "
                          f"{self._explain_exit(rc)}"
                          f"{self._stderr_tail()}")
            print(f"[video:{self.name}] {self.error}", flush=True)
            return False
        # Recorded from the codec the command ACTUALLY used, not from the settings
        # the caller passed. When raw_codec selects libx264_lossless the
        # settings dict still says ffv1, and a manifest that reported ffv1 for a
        # libx264 file would be describing a container that was never written.
        eff_enc = ("libx264_lossless" if raw_codec == "libx264_lossless"
                   else settings["encoder"])
        self.encoder_used = eff_enc
        self.pix_fmt_used = output_pix_fmt(
            eff_enc, "gray16le" if is_16bit else "gray", out_depth)
        self.lossless = is_lossless(
            eff_enc, settings["rate_control"], is_16bit, out_depth)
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
        """Set the PLAYBACK rate. This is a codec/container parameter only.

        P7H: this used to compute a stride and drop every Nth source frame so the
        file would land near the operator's requested rate. That is frame loss,
        and for an acquisition instrument it is unacceptable -- we record every
        frame the camera delivers.

        The requested rate is now purely the rate the container declares, so a
        166 fps source recorded at 30 simply PLAYS BACK ~5.5x slower at a smooth
        constant rate. That is the point: a constant container rate removes the
        variable-frame-rate playback problems, and it is never a licence to
        discard data. Real inter-frame timing is recovered afterwards from the
        `timestamp` / `perf_counter_ns` / `source_frame` columns in data.csv,
        because binding analysis to a constant framerate would always be an
        approximation.

        `source_fps` is accepted and ignored. It is kept in the signature so
        callers that already compute the camera's measured rate keep working.
        """
        self._min_gap = (1.0 / float(fps)) if fps and fps > 0 else 0.0
        self._stride = 0        # every source frame, always
        self._last_kept_t = None
        self.rate_warning = None

    def _stderr_tail(self, limit=400):
        """Last bytes of ffmpeg's stderr. ffmpeg can die before printing anything
        (empty tail), which is itself the diagnostic signal: an empty log plus a
        nonzero exit means it never got as far as parsing its arguments."""
        try:
            if self._log_file:
                self._log_file.flush()
            p = Path(f"{self.filepath}.log")
            if not p.exists():
                return ""
            data = p.read_bytes()[-limit:].decode("utf-8", "replace").strip()
            return f"; ffmpeg stderr: {data}" if data else \
                   "; ffmpeg stderr was empty (died before argument parsing)"
        except Exception:
            return ""

    def _explain_exit(self, rc):
        """Turn a raw Windows exit code into the one line that actually helps."""
        known = {
            0xC0000135: "STATUS_DLL_NOT_FOUND: a required DLL could not be loaded. "
                        "The ffmpeg on PATH cannot start in this process's environment.",
            0xC0000005: "STATUS_ACCESS_VIOLATION: ffmpeg crashed.",
            3221225781: "STATUS_DLL_NOT_FOUND: a required DLL could not be loaded. "
                        "The ffmpeg on PATH cannot start in this process's environment.",
            3221225477: "STATUS_ACCESS_VIOLATION: ffmpeg crashed.",
        }
        return known.get(rc, "ffmpeg exited before consuming any frames.")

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
            # Check the child BEFORE writing: once ffmpeg is gone, every write
            # raises Errno 22 and the real cause (its exit code) is lost. Naming
            # the dead encoder is what turns "encode write failed: [Errno 22]"
            # into an actionable message.
            rc = proc.poll()
            if rc is not None:
                self.error = (f"ffmpeg died (code {rc}) -- {self._explain_exit(rc)}"
                              f"{self._stderr_tail()}")
                print(f"[video:{self.name}] {self.error}", flush=True)
                break
            try:
                proc.stdin.write(data)
                self.written_count += 1
            except Exception as e:
                self.error = f"encode write failed: {e}"
                rc = proc.poll()
                if rc is not None:
                    self.error += (f" (ffmpeg had already exited with code {rc} -- "
                                   f"{self._explain_exit(rc)}{self._stderr_tail()})")
                print(f"[video:{self.name}] {self.error}", flush=True)
                break

    def write_frame(self, frame, source_frame=None) -> bool:
        """Called for EVERY captured frame. Never blocks on ffmpeg and never
        drops, except at the disk cap -- which is counted and reported.

        P7H: there is no rate governor here any more. The operator's fps is the
        container's playback rate; every frame that arrives is encoded. `skipped`
        is retained in the stats purely so that any future code which starts
        discarding frames again shows up as a non-zero number in the manifest
        rather than passing silently. In a correct session it is always 0.

        `source_frame` is the capture thread's index for this frame, recorded
        alongside the file so data.csv rows join to encoded frames 1:1.
        """
        if self.spool is None:
            return False
        if self.transform is not None:
            try:
                frame = self.transform(frame)
            except Exception as e:
                # A failed overlay must not cost us the frame. Write the frame
                # un-overlaid and record why, rather than dropping real data.
                self.error = self.error or f"transform failed: {e}"
        ok = self.spool.put(frame)
        if ok:
            # Only a frame the spool accepted is in the video, so only it goes in
            # the sidecar: video_frame k of the file is row k of frames.csv. A
            # refused frame (disk cap, ring full) is counted in `dropped` and
            # simply absent from both, which is how data.csv shows the gap.
            if source_frame is not None:
                self._source_frames.append(int(source_frame))
        else:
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

    def debug(self) -> dict:
        """Live state of this output, for diagnosing a stalled feeder.

        Added because a stalled raw saver was invisible from outside: raw.mkv sat
        at 0 MB while the UI reported frames captured, and every counter the
        status line showed was consistent with "slow" rather than with "the
        feeder thread is not running". This names the actual state instead.
        """
        sp = self.spool
        thr = self._thread
        proc = self.process
        return {
            "name": self.name,
            "backend": getattr(self, "spool_backend", "?"),
            "encoder": self.encoder_used,
            "spool_present": sp is not None,
            "spool_depth": sp.depth if sp is not None else 0,
            "spool_path": str(getattr(sp, "path", None) or ""),
            "written": self.written_count,
            "feeder_alive": bool(thr and thr.is_alive()),
            "ffmpeg_pid": getattr(proc, "pid", None),
            "ffmpeg_rc": (proc.poll() if proc is not None else None),
            "error": self.error,
        }

    def stats(self):
        # After stop() the spool is detached, so the drain-time counters are
        # held here. Reading `self.spool` post-stop returned the all-zero
        # fallback, and a finished recording reported zero frames captured.
        s = dict(self._final_spool_stats) if (self.spool is None and self._final_spool_stats) else (
            self.spool.stats() if self.spool else
            {"captured": 0, "encoded": 0, "peak_depth": 0, "dropped": 0, "queued": 0})
        s["written"] = self.written_count
        s["encoder"] = self.encoder_used
        s["pix_fmt"] = self.pix_fmt_used
        # Real bit-exactness of THIS output, distinct from `dropped` (frames the
        # camera never delivered). A hevc_nvenc processed.mkv is lossy even with
        # zero dropped frames; conflating the two is what made the manifest lie.
        s["lossless"] = self.lossless
        s["error"] = self.error
        # P7H: the requested rate is the CONTAINER's playback rate, not a
        # recording rate -- every frame is encoded and the file simply plays back
        # at this rate. `skipped` is kept as a tripwire and must read 0; it used
        # to be a normal non-zero number because frames were deliberately
        # resampled away, which for this instrument was unacceptable frame loss.
        s["skipped"] = self.skipped
        s["playback_fps"] = round(1.0 / self._min_gap, 3) if self._min_gap else None
        # PHASE 3: which spool actually buffered this session. Recorded because
        # the whole reason for the change is a performance claim, and a manifest
        # that cannot say which backend produced it cannot be used to check that
        # claim against a later session.
        s["spool_backend"] = getattr(self, "spool_backend", "ram")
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
