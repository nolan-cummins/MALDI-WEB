"""Basler and video-frame capture sources."""
from __future__ import annotations
import sys
import threading, time, os
from pathlib import Path
from .state import (state, state_lock, broadcast_frame, bus, Q_raw,
                    next_source_frame_n, rec_feed_put, rec_clip_put)
from . import timings

try:
    from pypylon import pylon as py
    HAS_PYPYLON = True
except ImportError:
    HAS_PYPYLON = False


# Acquisition never needs an exposure longer than one frame period. The sensor
# here happily reports a 10 s maximum, which is useless for this instrument: at
# 30 fps the frame period is 33.3 ms, so anything longer just smears motion and
# makes the histogram meaningless. This is the APPLICATION ceiling, applied on
# top of whatever the device reports -- the hardware limit stays authoritative
# for the lower bound and as a fallback if this is somehow larger.
EXPOSURE_MAX_MS = 33.0


# ── Unit conversions ──────────────────────────────────────────────
# The wire format is operator-facing (gain as a 0-100 percent, exposure in
# ms) and the device speaks its own units (hardware gain 0-48, exposure in
# us). These are pure functions on purpose: no camera handle, so the mapping
# is unit-testable without hardware, and both ends of the round trip live
# here rather than being scattered through the set/open paths.

def gain_pct_to_hw(pct, lo, hi):
    """0-100 gain percent -> hardware gain units, clamped at both ends.

    0% maps exactly to `lo` and 100% exactly to `hi` rather than relying on
    float round-off, so the ends of the slider always reach the ends of the
    sensor's range. Out-of-range input is clamped, not rejected: a percent
    is meaningless outside 0-100 anyway and the caller clamps upstream too.
    """
    if hi <= lo:
        return int(round(lo))
    pct = max(0.0, min(100.0, float(pct)))
    if pct <= 0.0:
        return int(round(lo))
    if pct >= 100.0:
        return int(round(hi))
    return int(round(lo + (hi - lo) * pct / 100.0))


def gain_hw_to_pct(hw, lo, hi):
    """Hardware gain units -> 0-100 percent. Inverse of the above."""
    if hi <= lo:
        return 0.0
    hw = max(float(lo), min(float(hi), float(hw)))
    return round((hw - float(lo)) * 100.0 / (float(hi) - float(lo)), 1)


def expo_ms_to_us(ms, lo_us, hi_us):
    """Exposure ms -> device us, clamped to the device's real range."""
    us = float(ms) * 1000.0
    us = max(float(lo_us), min(float(hi_us), us))
    return int(round(us))


def expo_us_to_ms(us):
    """Device us -> exposure ms, rounded so the value survives a round trip.

    3 decimals because the camera's range starts at 19 us, i.e. 0.019 ms.
    Fewer decimals and a short exposure cannot be represented at all; more and
    we carry float noise that shows up as a changed slider value after a
    restart.
    """
    return round(int(round(us)) / 1000.0, 3)


class CameraThread(threading.Thread):
    """Basler camera capture thread. Falls back to sim if no camera found."""
    def __init__(self, exposure=100, gain=0, width=1936, height=1216, bit_depth=8):
        super().__init__(daemon=True)
        self.exposure = exposure
        self.gain = gain
        self.width = width
        self.height = height
        # The depth the camera is asked to SEND. Decided before Open() so the
        # pixel format and the converter are configured together (Qt parity ,
        # see MALDI/camera.py:396-402), rather than opening at one depth and
        # undoing it in software every frame.
        self.bit_depth = 8 if int(bit_depth) != 12 else 12
        self.running = False
        self._stop_evt = threading.Event()
        self.camera = None
        self._converter = None
        self.fps = 60
        self.frame_id = 0
        self._fps_count = 0
        self._fps_started = time.monotonic()
        # What the camera actually negotiated, which can differ from the request
        # (a camera may only offer one format). Read back after Open and
        # published, so nothing has to assume the request was honoured.
        self.negotiated_12bit = False
        # Polled from the device at Open (see _poll_ranges). The defaults are a
        # safe 0-100% gain and a 1us-10s exposure so the sim path, a camera
        # with no Gain node, and the pre-open window all behave sensibly instead
        # of needing a special case at every use.
        self.gain_min, self.gain_max = 0, 100
        # Pre-open fallback, already capped: before _poll_ranges runs there is no
        # device to ask, and the UI must not be handed a 10 s ceiling in that
        # window. _poll_ranges tightens this further if the device is stricter.
        self.expo_min_us = 1
        self.expo_max_us = EXPOSURE_MAX_MS * 1000.0
        # The same two settings in operator units, kept alongside the hardware
        # values so /api/camera/info can report what the UI shows without
        # re-deriving it (and getting a different answer after a restart).
        self.gain_pct = 0.0
        self.exposure_ms = 0.1
        # Geometry requests are queued by set_settings (handler thread) and
        # drained by the capture loop, because applying them means stopping the
        # stream -- see _drain_pending/_reconfigure.
        self._geom_lock = threading.Lock()
        self._pending_geom = {}
        # Set once the capture thread has drained _pending_geom, so a caller that
        # needs the APPLIED geometry (to persist it) can wait for it instead of
        # reading back the value it merely requested.
        self._geom_done = threading.Event()
        self._geom_done.set()

    def wait_for_geometry(self, timeout=2.0):
        """Block until queued geometry has been applied. True if it was.

        set_settings only queues, so a caller that immediately reads cam.width
        gets the request back -- which is how a clamped or refused value used to
        get persisted as though it had been applied. The UI reconciles from
        /api/camera/info anyway; this exists for the config write.
        """
        return self._geom_done.wait(timeout)

    def set_settings(self, exposure=None, gain=None, width=None, height=None, fps=None, bit_depth=None):
        """Apply settings live to an open Basler camera; store for later open.

        `bit_depth`, `width` and `height` are queued and applied by the capture
        thread between frames, because all three are non-writable while the
        camera is grabbing. They take effect live; a restart is not required.
        """
        if exposure is not None:
            # `exposure` arrives in ms (operator unit); self.exposure stays in us
            # (device unit) because that is what the open path and the config
            # file speak. Convert once, here, at the boundary.
            self.exposure = expo_ms_to_us(exposure, self.expo_min_us, self.expo_max_us)
            if self.camera:
                # Through _set, which CLAMPS to the node's Min/Max. The old
                # direct ExposureTime.SetValue rejected anything outside the
                # camera's range outright, so an operator asking for a gain or
                # exposure the camera cannot deliver got a silent no-op.
                self._set(self.camera.ExposureTime, self.exposure, "exposure")
                # Store what the camera ACTUALLY has, so the value reported back
                # to the UI is the applied one, not the requested one.
                self.exposure = int(self.camera.ExposureTime.Value)
            self.exposure_ms = expo_us_to_ms(self.exposure)
            # Exposure sets the frame period when the sensor is exposure-limited,
            # so the nominal rate moves with it, not only with Open.
            if self.camera is not None:
                self._refresh_nominal_fps()
        if gain is not None:
            # `gain` arrives as a 0-100 percent and is stored in hardware units.
            # This is the path that used to skip _set: gain 100 on a camera
            # whose Gain max is 48 threw OutOfRange, the exception was
            # swallowed with a print, and the camera silently stayed at 0
            # while /api/state kept reporting 100. A dark scene then looked
            # like a dead sensor because nothing was ever applied.
            self.gain = gain_pct_to_hw(gain, self.gain_min, self.gain_max)
            if self.camera:
                self._set(self.camera.Gain, self.gain, "gain")
                self.gain = int(self.camera.Gain.Value)
            # Derive the percent from what was APPLIED, not from the request, so
            # a camera that clamped or rounded reports the truth.
            self.gain_pct = gain_hw_to_pct(self.gain, self.gain_min, self.gain_max)
        if bit_depth in (8, 12):
            # Recorded for the NEXT open; the endpoint restarts the camera to
            # apply it, which also rebuilds the converter. Deliberately NOT
            # queued live: the endpoint already restarts, and doing both would
            # write PixelFormat twice and race the restart against the capture
            # thread. _apply_geometry still handles a queued bit_depth for any
            # caller that needs the live path.
            self.bit_depth = int(bit_depth)
        # Geometry is QUEUED, not written here. This method is called from the
        # HTTP handler thread while the capture thread is inside
        # RetrieveResult; calling StopGrabbing on the camera from underneath it
        # is unsafe, and writing Width while grabbing is refused by pylon anyway.
        # The capture thread drains this between frames, which is where the
        # stop/write/restart cycle can actually happen.
        if width is not None and int(width) > 0:
            self.width = int(width)
            self._queue_geometry(width=self.width)
        if height is not None and int(height) > 0:
            self.height = int(height)
            self._queue_geometry(height=self.height)
        if fps is not None and int(fps) > 0:
            self.fps = int(fps)

    def _queue_geometry(self, width=None, height=None, bit_depth=None):
        """Record a geometry request for the capture thread to apply."""
        with self._geom_lock:
            self._pending_geom.update(
                {k: v for k, v in (("width", width), ("height", height),
                                   ("bit_depth", bit_depth)) if v is not None}
            )
        # Cleared under the lock so a wait can never observe a "done" that
        # predates the request being recorded.
        self._geom_done.clear()

    def _drain_pending(self):
        """Apply queued geometry. Capture thread only, called between frames."""
        with self._geom_lock:
            req = self._pending_geom
            self._pending_geom = {}
            had_work = bool(req)
        try:
            if not had_work or not self.camera:
                return
            self._reconfigure(lambda: self._apply_geometry(req))
        finally:
            if had_work:
                self._geom_done.set()

    def _apply_geometry(self, req):
        def apply():
            if "width" in req:
                self._set(self.camera.Width, req["width"], "width")
            if "height" in req:
                self._set(self.camera.Height, req["height"], "height")
            if "bit_depth" in req:
                self._apply_pixel_format()
                fmt = self.camera.PixelFormat.Value
                is_16 = fmt in ("Mono12", "Mono12p", "Mono12Packed")
                self.negotiated_12bit = is_16
                self._converter.OutputPixelFormat = (py.PixelType_Mono16 if is_16
                                                     else py.PixelType_Mono8)
                with state_lock:
                    state.camera_bit_depth = 12 if is_16 else 8
                print(f"[camera] live bit-depth switch -> {fmt}", flush=True)
            # Read back what was APPLIED, not what was asked for. A sensor that
            # refused or rounded the geometry must be reported as it is, or the
            # UI keeps showing the request that did not happen.
            try:
                self.width = int(self.camera.Width.Value)
                self.height = int(self.camera.Height.Value)
            except Exception:
                pass
            # Height and exposure both move ResultingFrameRate. Leaving the
            # published nominal at its open-time value is what made the live
            # fps/max_fps readout stale until the camera was refreshed.
            self._refresh_nominal_fps()

        self._reconfigure(apply)

    def _refresh_nominal_fps(self, quiet=True):
        """Re-read the sensor's ACTUAL rate and publish it.

        `ResultingFrameRate` moves with height and exposure, not just with Open.
        It used to be read in exactly one place -- the open path -- so after a
        height change the UI kept showing the rate from open time: measured
        432.0 fps against a stale "ceiling" of 213.7, which is also how a live
        slider looked like it needed a camera refresh to take effect.

        Read failure is reported once and leaves the last known value rather than
        zeroing it, so an unreadable node cannot invent a bogus budget.
        """
        self.fps = None
        for node_name in ("ResultingFrameRate", "ResultingFPS"):
            try:
                self.fps = float(getattr(self.camera, node_name).Value)
                break
            except Exception:
                continue
        if not self.fps or self.fps <= 0:
            self.fps = 0.0
            if not quiet:
                print("[camera] neither ResultingFrameRate nor ResultingFPS is "
                      "readable; source rate unknown and the timing budget is "
                      "disabled", flush=True)
        with state_lock:
            state.fps_nominal = self.fps
        return self.fps

    def _poll_ranges(self):
        """Read the device's real gain/exposure limits, right after Open.

        The point of normalizing gain to a percent is that the operator should
        not have to know this camera's max is 48 while another's is 255. That
        only works if the range comes from the device rather than a constant, so
        it is polled here and nowhere else. A node that is missing or unreadable
        leaves the conservative defaults in place instead of raising , a camera
        without a Gain node is a real thing and must not stop the open.
        """
        def _limits(node_name, lo_default, hi_default):
            try:
                node = getattr(self.camera, node_name)
                lo, hi = float(node.Min), float(node.Max)
            except Exception as e:
                print(f"[camera] {node_name} range unreadable ({e}); "
                      f"using default {lo_default}-{hi_default}", flush=True)
                return lo_default, hi_default
            if hi <= lo:          # degenerate node; keep the defaults
                return lo_default, hi_default
            return lo, hi

        self.gain_min, self.gain_max = _limits("Gain", 0, 100)
        expo_lo, expo_hi = _limits("ExposureTime", 1, 10_000_000)
        # Cap the reported range at the application ceiling, so the UI cannot
        # offer a 10 s exposure. The device may well allow it; this instrument
        # has no use for it. min() so a camera whose real max is already tighter
        # is never widened.
        self.expo_min_us = expo_lo
        self.expo_max_us = min(expo_hi, EXPOSURE_MAX_MS * 1000.0)
        print(f"[camera] ranges: gain {self.gain_min}-{self.gain_max} hw, "
              f"exposure {self.expo_min_us}-{self.expo_max_us} us "
              f"({expo_us_to_ms(self.expo_min_us)}-{expo_us_to_ms(self.expo_max_us)} ms)",
              flush=True)

    def _apply_pixel_format(self) -> str:
        """Ask the camera for the configured depth, with graceful fallback.

        Each depth has a preferred spelling and two fallbacks, because GenICam
        cameras differ on whether they expose the packed ("12p") or unpacked
        ("12") form, and this one offers both. Every candidate is tried in
        order and the first the camera accepts wins; a camera that offers
        neither is left on its default rather than aborting the open, which is
        what the old bare `except: pass` did , but now it is reported instead of
        failing silently.

        Returns the format actually set.
        """
        if self.bit_depth == 12:
            candidates = ("Mono12p", "Mono12", "Mono12Packed")
        else:
            candidates = ("Mono8",)
        for fmt in candidates:
            try:
                self.camera.PixelFormat.Value = fmt
                return fmt
            except Exception:
                continue
        current = self.camera.PixelFormat.Value
        print(f"[camera] camera does not offer a {self.bit_depth}-bit format; "
              f"staying on {current}")
        return current

    def _set(self, node, value, label=""):
        """Guarded camera-node write; clamp to Min/Max and snap to Inc.

        The Inc snap is not cosmetic. Geometry nodes on this camera step by 2
        (MALDI/camera.py:409-413 reads `Inc` and floors the request onto it), so
        a width of 1281 is OutOfRange even though it is comfortably between Min
        and Max. Clamping alone therefore still refuses perfectly reasonable
        odd values, and the operator sees a silent no-op for a slider that is
        only ever off by one.
        """
        try:
            if hasattr(node, "Min"):
                value = max(node.Min, min(node.Max, value))
            # Snap to the node's increment, anchored at Min (which is itself a
            # multiple of Inc on SFNC devices), then re-clamp: flooring could
            # otherwise land one step below Min.
            #
            # Read defensively. `getattr(node, "Inc", 0)` is NOT enough: float
            # nodes (Gain, AcquisitionFrameRate) have no increment and pylon
            # RAISES RuntimeException from the Inc getter rather than raising
            # AttributeError, which getattr's default does not catch. That
            # exception propagated out of _set and the write never happened --
            # gain silently stayed 0 while the API reported the requested percent.
            try:
                inc = node.Inc
            except Exception:
                inc = 0
            if inc:
                lo = node.Min
                value = min(max(lo + int((value - lo) // inc) * inc, lo), node.Max)
            node.SetValue(value)
        except Exception as e:
            print(f"[camera] {label or 'setting'} skipped: {e}")

    def _reconfigure(self, fn):
        """Run `fn` against nodes that are only writable while not grabbing.

        Width, Height and PixelFormat are not writable on a grabbing camera --
        pylon answers AccessException "Node is not writable". The Qt
        implementation this app was ported from works around exactly that, by
        stopping the stream, writing, and restarting
        (MALDI/camera.py:384-429). Doing the write inline while grabbing is what
        made geometry changes look like "applies at next open": the write was
        refused and swallowed, and the value was only ever really applied by
        whatever restarted the camera later.

        Caller must be the capture thread -- StopGrabbing while another thread
        sits in RetrieveResult is not safe.
        """
        was_grabbing = False
        try:
            was_grabbing = self.camera is not None and self.camera.IsGrabbing()
        except Exception:
            pass
        if was_grabbing:
            try:
                self.camera.StopGrabbing()
            except Exception as e:
                print(f"[camera] StopGrabbing before reconfigure: {e}")
        try:
            fn()
        finally:
            if was_grabbing:
                try:
                    self.camera.StartGrabbing(py.GrabStrategy_OneByOne)
                except Exception as e:
                    print(f"[camera] StartGrabbing after reconfigure: {e}; "
                          f"stream is down until restart")

    def run(self):
        if not HAS_PYPYLON:
            self._report_error("pypylon not installed, camera unavailable")
            return
        try:
            tl_factory = py.TlFactory.GetInstance()
            devices = tl_factory.EnumerateDevices()
            if not devices:
                self._report_error("No Basler cameras detected")
                return
            self.camera = py.InstantCamera(tl_factory.CreateDevice(devices[0]))
            self.camera.Open()
            # Before any node write: the real limits decide what a given percent
            # or ms actually becomes on THIS camera.
            self._poll_ranges()

            # Qt-parity open sequence (MALDI/camera.py , proven on this camera).
            # The pixel format is chosen from the CONFIGURED depth rather than
            # hardcoded, and the converter below is configured to match. The
            # previous version hardcoded Mono12p here, which silently overrode
            # whatever bit depth had been applied, and then the capture path paid
            # a software reduce on every frame to undo it. That reduce measured
            # 7.5 ms/frame on this camera , the single largest item in the frame.
            self._apply_pixel_format()
            try: self.camera.ExposureAuto.Value = "Off"
            except Exception as e: print(f"[camera] exposure auto: {e}")
            self._set(self.camera.ExposureTime, self.exposure, "exposure")
            try:
                self.exposure = int(self.camera.ExposureTime.Value)
            except Exception:
                pass
            self.exposure_ms = expo_us_to_ms(self.exposure)
            # The camera's ACTUAL frame rate, and the number the timings budget
            # is measured against.
            #
            # This read `ResultingFPS`, which does not exist on this Basler, and
            # the bare `except` around it fell through to a 1_000_000/exposure
            # guess. With a 100 us exposure that guess is 10,000 fps against a
            # camera doing 165, so `fps_nominal` reported 10000 and every
            # headroom calculation built on it was nonsense. The bare except
            # turned a missing node into a confident wrong number, which is the
            # failure this whole module exists to prevent.
            #
            # The real node here is `ResultingFrameRate` (165.645 measured).
            # Both names are tried because vendors differ, and if neither is
            # readable we say so rather than inventing a rate. Shared with the
            # live geometry/exposure path, which must republish it too.
            self._refresh_nominal_fps(quiet=False)
            self._set(self.camera.Gain, self.gain, "gain")
            try:
                self.gain = int(self.camera.Gain.Value)
            except Exception:
                pass
            self.gain_pct = gain_hw_to_pct(self.gain, self.gain_min, self.gain_max)
            # Publish what the camera ACTUALLY opened with. Without this the app
            # reported the pre-restart values from state for the whole life of the
            # new thread, so a restart that quietly changed a setting looked like
            # nothing had happened.
            with state_lock:
                state.camera_exposure = int(self.exposure)
                state.camera_gain = int(self.gain)
            self._set(self.camera.Width, self.width, "width")
            self._set(self.camera.Height, self.height, "height")
            try: self.camera.AcquisitionFrameRateEnable.Value = False
            except Exception as e: print(f"[camera] framerate enable: {e}")
            # Qt parity (MALDI/camera.py:262). Without this the camera free-runs
            # at whatever rate it likes and `ResultingFrameRate` reflects a
            # cadence nobody asked for rather than the one intended.
            self._set(self.camera.AcquisitionFrameRate, 1000, "acquisition fps")
            try:
                self.camera.DeviceLinkThroughputLimitMode.SetValue("On")
                self.camera.DeviceLinkThroughputLimit.SetValue(419000000)
            except Exception as e: print(f"[camera] throughput limit: {e}")

            fmt = self.camera.PixelFormat.Value
            is_16bit = fmt in ("Mono12", "Mono12p", "Mono12Packed")
            self.negotiated_12bit = is_16bit
            # Qt parity: pylon's own converter → Mono16 MSB-aligned (or Mono8).
            # NO OpenCV Bayer demosaic , the sensor outputs grayscale, and
            # Bayer-decoding gray frames produced the black-stream bug.
            self._converter = py.ImageFormatConverter()
            self._converter.OutputPixelFormat = (py.PixelType_Mono16 if is_16bit
                                                 else py.PixelType_Mono8)
            # LSB-aligned, deliberately. With MSB alignment pylon packs the
            # 12-bit value into the HIGH nibble of the 16-bit word, so the array
            # ranges 0..65520 , measured on this camera at max gain/exposure,
            # where MSB gave max 65520 and LSB gave 4095 for the same frame.
            # That is a container detail leaking into every consumer: thresholds
            # would have to be 0..65520, the histogram axis 0..65520, and
            # full-scale log/CLAHE normalisation all shifted. Right-justified,
            # the 12-bit value IS the number in the array, 0..4095, which is
            # what "12-bit" means to an operator and to every threshold,
            # plot and CSV column in the app.
            self._converter.OutputBitAlignment = py.OutputBitAlignment_LsbAligned
            if is_16bit != (self.bit_depth == 12):
                # The camera did not give us the depth that was asked for. Say so
                # rather than let the rest of the app assume it got what it
                # requested , a camera that only offers Mono8 would otherwise
                # silently run a 12-bit session at 8 bits.
                print(f"[camera] requested {self.bit_depth}-bit but camera offers "
                      f"{fmt}; continuing at the camera's depth")
            with state_lock:
                state.camera_bit_depth = 12 if is_16bit else 8
            print(f"[camera] opened {self.camera.DeviceInfo.GetFriendlyName()} "
                  f"format={fmt} 16bit={is_16bit}")

            try:
                self.camera.MaxNumBuffer.Value = 64
            except Exception:
                pass
            self.camera.StartGrabbing(py.GrabStrategy_OneByOne)
            if self._stop_evt.is_set():
                self.camera.Close()
                return
            self.running = True
            with state_lock:
                state.devices.camera = "streaming"
            self._capture_loop()
        except Exception as e:
            self._report_error(f"Camera error: {e}")

    def _capture_loop(self):
        import cv2
        errors = 0
        is_16 = getattr(self, "negotiated_12bit", False)
        # A new source starts its drop count from zero, so a number left over
        # from the previous source is never presented as this one's history.
        with state_lock:
            state.frames_dropped = 0
        while self.running and self.camera and self.camera.IsGrabbing() and not self._stop_evt.is_set():
            try:
                # Apply any queued geometry before taking the next frame. This is
                # the ONLY safe place: the stream gets stopped and restarted, so
                # doing it from the handler thread would pull the camera out from
                # under the RetrieveResult below.
                self._drain_pending()
                # Timings: `grab` is the SOURCE cost (camera transfer + pylon's
                # unpack) and is deliberately kept separate from everything
                # below. Conflating the two is what made a bad benchmark report
                # a phantom hardware ceiling , see app/timings.py.
                t_frame = time.perf_counter()
                grab = self.camera.RetrieveResult(1000, py.TimeoutHandling_ThrowException)
                if grab.GrabSucceeded():
                    # When this frame reached the host. Stamped before the
                    # 12-bit convert below, so the recorded time is the
                    # arrival, not arrival plus unpack.
                    t_grab_ns = time.perf_counter_ns()
                    # Bump the frame counter before any timing is recorded for
                    # this frame, so every row recorded below stamps the same
                    # sequence number and liveness compares like with like.
                    timings.tick()
                    if is_16:
                        img = self._converter.Convert(grab).GetArray()
                    else:
                        img = grab.Array  # native 2D uint8 numpy array, zero copy
                    timings.record("Capture", "grab", (time.perf_counter() - t_frame) * 1000.0)
                    # Handed to ingest_frame as 2-D, exactly as pylon produced it.
                    # There used to be a cv2.cvtColor(img, COLOR_GRAY2BGR) here,
                    # which tripled the frame from 2.35 MB to 7.06 MB so that
                    # every filter downstream could immediately convert it back
                    # to grey again. Nothing in the pipeline needs 3 channels:
                    # the sensor is monochrome and the display JPEG is served
                    # from whatever this produces.
                    #
                    # P7C: the capture thread now does grab + enqueue and
                    # nothing else. Filtering, tracking and the display publish
                    # all happen downstream on their own threads, so a slow
                    # consumer can no longer stall the camera -- it drops a
                    # frame in the pool instead, and says so in
                    # `pool_drops_raw`. The index is stamped HERE, at the grab:
                    # it is the join key for data.csv rows and encoded frames,
                    # and a value minted further down the chain could belong to
                    # a different frame than the one travelling with it.
                    source_frame_n = next_source_frame_n()
                    t_hand = time.perf_counter()
                    Q_raw.put(img, source_frame_n)
                    # P7H: fan out to the recorder as well. The recorder must see
                    # EVERY frame, so it cannot share the single-slot pool above --
                    # the filter thread is already its consumer. One extra lock +
                    # append, paid only while recording, and it happens here on the
                    # capture thread so the recorder's latency never feeds back
                    # into the grab loop.
                    if state.recording:
                        rec_feed_put("raw", img, source_frame_n, t_grab_ns)
                    # Array-wise split recording: one attribute read per frame.
                    clip = state.rec_clip
                    if clip is not None:
                        rec_clip_put(clip, img, source_frame_n, t_grab_ns)
                    # P7E: the capture thread's own work beyond the source cost.
                    # Recorded so `frame_total` reconciles: grab + handoff is
                    # now everything this thread does.
                    timings.record("Capture", "handoff",
                                   (time.perf_counter() - t_hand) * 1000.0)
                    self.frame_id += 1
                    self._fps_count += 1
                    elapsed = time.monotonic() - self._fps_started
                    if elapsed >= 0.5:
                        with state_lock:
                            state.fps_measured = self._fps_count / elapsed
                            state.fps = self.fps
                            # P7C: read the pool on the SAME window that already
                            # reports the capture rate, so the rate and the loss
                            # figure that qualifies it come from one sample
                            # rather than two timers that can disagree.
                            state.pool_drops_raw = Q_raw.drops
                        self._fps_count = 0
                        # MUST stay inside this branch. Resetting the window
                        # clock on every frame makes `elapsed` never reach 0.5,
                        # so the count never resets and the reported rate
                        # collapses , which is exactly what happened when this
                        # line was dedented while removing the duplicate
                        # broadcast, and the symptom was a live camera
                        # streaming at 113 real fps while reporting 1.5.
                        self._fps_started = time.monotonic()
                    # No broadcast here: ingest_frame() already published the
                    # filtered frame. This line used to broadcast the UNFILTERED
                    # frame a second time, so every frame went out twice , once
                    # filtered, once raw , and the display could show either. It
                    # also read a `frame` name that no longer existed once the
                    # BGR inflation was removed, which is how that surfaced.
                    # One publish per frame, from one place.
                    # Total is everything from the start of the grab to the end
                    # of ingest_frame, i.e. one whole turn of this loop.
                    timings.record("Total", "frame_total", (time.perf_counter() - t_frame) * 1000.0)
                    errors = 0
                # The driver's OWN drop count, read off the result before it is
                # released. This is what makes the counter mean something: it is
                # the number of frames the sensor produced that we never
                # retrieved, not an inference from our own timing. Measured on
                # this camera, 0 when the loop keeps up and 42 over 30 pulls
                # when it does not, which is the difference between reporting
                # 166 fps and 116 fps honestly.
                #
                # Only LatestImageOnly populates this, and that is already the
                # grab strategy in use. Read it even on a FAILED grab: skips
                # accumulate whether or not this particular result succeeded.
                try:
                    skipped = grab.GetNumberOfSkippedImages()
                    if skipped:
                        with state_lock:
                            state.frames_dropped += int(skipped)
                except Exception:
                    pass  # not all transports expose it; never fail a frame over it
                grab.Release()
            except py.TimeoutException:
                continue  # Qt parity: timeouts are safe to ignore
            except Exception as e:
                if not self.running or self._stop_evt.is_set():
                    break
                msg = str(e)
                if "does not exist" in msg or "has been removed" in msg:
                    self._report_error("Camera disconnected")
                    break
                errors += 1
                print(f"[camera] grab error {errors}: {e}")
                if errors >= 10:  # tolerate transient hot-plug hiccups
                    self._report_error(f"Grab error: {e}")
                    break

    def _report_error(self, msg):
        with state_lock:
            state.devices.camera = "error"
            state.last_error = msg
        print(f"[camera] {msg}")

    def stop(self):
        self.running = False
        self._stop_evt.set()
        if self.camera:
            try:
                if self.camera.IsGrabbing():
                    self.camera.StopGrabbing()
                self.camera.Close()
            except:
                pass


class VideoLoader(threading.Thread):
    """Reads video file frames and broadcasts them."""
    def __init__(self, filepath: str, display_fps=30):
        super().__init__(daemon=True)
        self.filepath = filepath
        self.display_fps = display_fps
        self.running = False
        self._stop_evt = threading.Event()
        self.paused = False
        self.cap = None
        self.fps = 30
        self.frame_index = 0
        self.total_frames = 0
        self._control_lock = threading.Lock()
        self._restart = threading.Event()
        # Playback rate multiplier. 1.0 is real time; 0.5 is half speed. The
        # pacer divides frame_time by it, so a slower rate means LONGER between
        # frames (easy to get backwards).
        self.speed = 1.0
        # The rate the pacer's clock is currently anchored to. Diffed against
        # `speed` each frame to detect a mid-clip change (see run()).
        self._speed_applied = 1.0

    def set_speed(self, rate: float):
        """Set the playback rate. Clamped to a sane 0.1x..8x range.

        Read under the same lock as `paused` so the pacer always sees a
        consistent pair, and rejects nonsense rather than dividing by zero.
        """
        try:
            rate = float(rate)
        except (TypeError, ValueError):
            raise ValueError("speed must be a number")
        rate = max(0.1, min(8.0, rate))
        with self._control_lock:
            self.speed = rate
        # Published to state so the UI shows the true rate after a reload, the
        # same way `paused` is. Guarded by token: a straggler from a source the
        # operator already replaced must not stamp its rate on the new one.
        with state_lock:
            if getattr(self, "token", None) == state.source_token:
                state.video_speed = rate
        return rate

    def set_settings(self, exposure=None, gain=None, width=None, height=None, fps=None, bit_depth=None):
        """Video file source: nothing to apply live (fps comes from the file)."""
        pass

    def run(self):
        import cv2
        self.cap = cv2.VideoCapture(self.filepath)
        if not self.cap.isOpened():
            print(f"[video] Failed to open {self.filepath}")
            return
        self.fps = self.cap.get(cv2.CAP_PROP_FPS) or 30
        self.total_frames = int(self.cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        with state_lock:
            state.fps = state.fps_nominal = self.fps
            state.fps_measured = 0.0
            state.source_type = "video"
            state.source_path = self.filepath
            state.source_token += 1
            self.token = state.source_token
            state.video_total_frames = self.total_frames
            state.video_duration = self.total_frames / max(self.fps, 1)
            # A new clip always starts at real time; the previous source's rate
            # must not silently carry over into the next recording.
            state.video_speed = 1.0
            self.speed = self._speed_applied = 1.0
        if self._stop_evt.is_set():  # stopped before we finished opening
            self.cap.release()
            return
        self.running = True
        frame_time = 1.0 / max(self.fps, 1)
        start = time.monotonic()
        frame_idx = 0
        # Measured rate is tracked separately from the file's nominal rate: if
        # decode + filter + track cannot keep up, the operator must see the real
        # number rather than the number printed in the container header.
        measure_start = start
        measure_frames = 0
        with state_lock:
            state.devices.camera = "video"
            state.fps = self.fps
            # Same reset as the camera path: this source's drop count starts at
            # zero rather than inheriting the previous source's.
            state.frames_dropped = 0
        while self.running and not self._stop_evt.is_set():
            if self._restart.is_set():
                self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                frame_idx = self.frame_index = 0
                start = time.monotonic()
                self._restart.clear()
            with self._control_lock:
                paused = self.paused
                speed = self.speed
            if paused:
                time.sleep(0.03)
                # Re-anchor the clock to "now" so resuming does not try to catch
                # up on the frames that elapsed while paused (which at speed > 1
                # is a burst of dozens of instant frames).
                start = time.monotonic() - frame_idx * frame_time
                with state_lock:
                    if state.source_token == self.token:
                        state.video_paused = True
                continue
            with state_lock:
                if state.source_token == self.token:
                    state.video_paused = False
            # `decode` is the source cost for a file and is recorded under its
            # own name , NOT as "grab". A file has no camera transfer, and the
            # UI greys the row out on live video precisely because of that.
            t_frame = time.perf_counter()
            ret, frame = self.cap.read()
            if ret:
                timings.record("Capture", "decode", (time.perf_counter() - t_frame) * 1000.0)
            if not ret:
                self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                frame_idx = self.frame_index = 0
                start = time.monotonic()
                continue
            # Same per-frame tick as the camera path, so liveness works
            # identically for a file source.
            timings.tick()
            # P7C: same split as the live camera. VideoLoader is a second
            # producer and used to keep the old inline call, which would have
            # left every file-driven suite measuring the pre-split path while
            # the live path looked correct.
            idx_n = next_source_frame_n()
            Q_raw.put(frame, idx_n)
            # P7H: the file source never published `pool_drops_raw`, so a
            # file-driven recording's manifest reported ZERO pre-filter drops no
            # matter how many frames the filter thread actually lost. That made
            # processed.mkv's shortfall unexplainable from the manifest, and the
            # check that cross-checks the two correctly refused to accept it. The
            # live path has published this since 7C; this is the same line, and
            # its absence is why a file-driven session looked cleaner than it was.
            state.pool_drops_raw = Q_raw.drops
            # P7H: same recorder fan-out as the live path, so a file-driven
            # recording exercises the identical code and not a parallel one.
            if state.recording:
                rec_feed_put("raw", frame, idx_n, time.perf_counter_ns())
            clip = state.rec_clip
            if clip is not None:
                rec_clip_put(clip, frame, idx_n, time.perf_counter_ns())
            frame_idx += 1
            self.frame_index = frame_idx
            measure_frames += 1
            with state_lock:
                if state.source_token == self.token:
                    state.video_frame = frame_idx
            now = time.monotonic()
            # perf_counter here, NOT `now`: t_frame is a perf_counter and the two
            # clocks have different epochs, so mixing them produced a nonsense
            # total (19 ms against a 3.6 ms sum) until the self-check in
            # get_timings() flagged it. Exactly what that check is for.
            timings.record("Total", "frame_total",
                           (time.perf_counter() - t_frame) * 1000.0)
            window = now - measure_start
            if window >= 0.5:
                with state_lock:
                    if state.source_token == self.token:
                        state.fps_measured = measure_frames / window
                measure_frames = 0
                measure_start = now
            # absolute-deadline pacing: decode time doesn't slow the rate.
            # `speed` divides the interval, so 0.5x doubles the wait and 2x
            # halves it. Re-anchored on every change so switching rate mid-clip
            # does not make the loop try to replay (or skip) the whole backlog.
            if speed != self._speed_applied:
                start = now - frame_idx * frame_time / speed
                self._speed_applied = speed
            deadline = start + frame_idx * frame_time / speed
            delay = deadline - now
            # A file has no driver to interrogate and no frames to drop.
            # cap.read() hands back the next frame in file order every time, so
            # a missed pacer deadline means this loop is running BEHIND schedule,
            # not that a frame was skipped: the frame still gets ingested, just
            # late. Counting lateness here made "frames dropped" climb steadily
            # for a file that was in fact delivering every frame it had, and
            # there is nothing to recover because nothing was lost.
            #
            # This deliberately does NOT increment state.frames_dropped. That
            # counter is for the live camera, where it comes from the driver's
            # own GetNumberOfSkippedImages (see _capture_loop) and means real
            # frames the sensor produced that we never retrieved. Reusing it
            # for a file made the two sources report the same number for
            # completely different things.
            #
            # Being unable to keep up is still visible, which is what an
            # operator actually needs to know: fps_measured (above) is the rate
            # this loop really achieved, against fps from the container header.
            if delay > 0:
                time.sleep(delay)
        if self.cap:
            self.cap.release()

    def pause(self):
        with self._control_lock: self.paused = True

    def resume(self):
        with self._control_lock: self.paused = False

    def restart(self):
        with self._control_lock: self.paused = False
        self._restart.set()


    def stop(self):
        self.running = False
        self._stop_evt.set()