"""Basler and video-frame capture sources."""
from __future__ import annotations
import threading, time, os
from pathlib import Path
from .state import state, state_lock, broadcast_frame, bus
from .filters import ingest_frame

try:
    from pypylon import pylon as py
    HAS_PYPYLON = True
except ImportError:
    HAS_PYPYLON = False


class CameraThread(threading.Thread):
    """Basler camera capture thread. Falls back to sim if no camera found."""
    def __init__(self, exposure=100, gain=0, width=1936, height=1216):
        super().__init__(daemon=True)
        self.exposure = exposure
        self.gain = gain
        self.width = width
        self.height = height
        self.running = False
        self._stop_evt = threading.Event()
        self.camera = None
        self._converter = None
        self.fps = 60
        self.frame_id = 0
        self._fps_count = 0
        self._fps_started = time.monotonic()

    def set_settings(self, exposure=None, gain=None, width=None, height=None, fps=None, bit_depth=None):
        """Apply settings live to an open Basler camera; store for later open."""
        if exposure is not None:
            self.exposure = int(exposure)
            if self.camera:
                try: self.camera.ExposureTime.SetValue(self.exposure)
                except Exception as e: print(f"[camera] exposure error: {e}")
        if gain is not None:
            self.gain = int(gain)
            if self.camera:
                try: self.camera.Gain.SetValue(self.gain)
                except Exception as e: print(f"[camera] gain error: {e}")
        if bit_depth in (8, 12):
            self.bit_depth = int(bit_depth)
            if self.camera:
                try: self.camera.PixelFormat.SetValue("Mono12" if bit_depth == 12 else "Mono8")
                except Exception as e: print(f"[camera] pixel format error: {e}")
        if width is not None and int(width) > 0:
            self.width = int(width)
        if height is not None and int(height) > 0:
            self.height = int(height)
        if fps is not None and int(fps) > 0:
            self.fps = int(fps)

    def _set(self, node, value, label=""):
        """Guarded camera-node write; clamp to Min/Max and never abort open."""
        try:
            if hasattr(node, "Min"):
                value = max(node.Min, min(node.Max, value))
            node.SetValue(value)
        except Exception as e:
            print(f"[camera] {label or 'setting'} skipped: {e}")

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

            # Qt-parity open sequence (MALDI/camera.py — proven on this camera)
            try:
                self.camera.PixelFormat.Value = "Mono12p"
            except Exception:
                try: self.camera.PixelFormat.Value = "Mono12"
                except Exception: pass
            try: self.camera.ExposureAuto.Value = "Off"
            except Exception as e: print(f"[camera] exposure auto: {e}")
            self._set(self.camera.ExposureTime, self.exposure, "exposure")
            try:
                self.fps = float(self.camera.ResultingFPS.Value)
            except Exception:
                self.fps = 1_000_000.0 / max(float(self.exposure), 1.0)
            with state_lock:
                state.fps_nominal = self.fps
            self._set(self.camera.Gain, self.gain, "gain")
            self._set(self.camera.Width, self.width, "width")
            self._set(self.camera.Height, self.height, "height")
            try: self.camera.AcquisitionFrameRateEnable.Value = False
            except Exception as e: print(f"[camera] framerate enable: {e}")
            try:
                self.camera.DeviceLinkThroughputLimitMode.SetValue("On")
                self.camera.DeviceLinkThroughputLimit.SetValue(419000000)
            except Exception as e: print(f"[camera] throughput limit: {e}")

            fmt = self.camera.PixelFormat.Value
            is_16bit = fmt in ("Mono12", "Mono12p", "Mono12Packed")
            self.bit_depth = 12 if is_16bit else 8
            # Qt parity: pylon's own converter → Mono16 MSB-aligned (or Mono8).
            # NO OpenCV Bayer demosaic — the sensor outputs grayscale, and
            # Bayer-decoding gray frames produced the black-stream bug.
            self._converter = py.ImageFormatConverter()
            self._converter.OutputPixelFormat = (py.PixelType_Mono16 if is_16bit
                                                 else py.PixelType_Mono8)
            self._converter.OutputBitAlignment = py.OutputBitAlignment_MsbAligned
            print(f"[camera] opened {self.camera.DeviceInfo.GetFriendlyName()} "
                  f"format={fmt} 16bit={is_16bit}")

            self.camera.StartGrabbing(py.GrabStrategy_LatestImageOnly)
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
        while self.running and self.camera and self.camera.IsGrabbing() and not self._stop_evt.is_set():
            try:
                grab = self.camera.RetrieveResult(1000, py.TimeoutHandling_ThrowException)
                if grab.GrabSucceeded():
                    img = self._converter.Convert(grab).GetArray()  # 2-D uint16/uint8 gray
                    frame = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
                    ingest_frame(frame)
                    self.frame_id += 1
                    self._fps_count += 1
                    elapsed = time.monotonic() - self._fps_started
                    if elapsed >= 0.5:
                        with state_lock:
                            state.fps_measured = self._fps_count / elapsed
                            state.fps = self.fps
                        self._fps_count = 0
                        self._fps_started = time.monotonic()
                    broadcast_frame(frame)
                    errors = 0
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
            ret, frame = self.cap.read()
            if not ret:
                self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                frame_idx = self.frame_index = 0
                start = time.monotonic()
                continue
            ingest_frame(frame)
            frame_idx += 1
            self.frame_index = frame_idx
            measure_frames += 1
            with state_lock:
                if state.source_token == self.token:
                    state.video_frame = frame_idx
            now = time.monotonic()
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