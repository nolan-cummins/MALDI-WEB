"""Video recording via ffmpeg subprocess."""
from __future__ import annotations
import subprocess, threading, time, queue
from pathlib import Path


class VideoSaver:
    """Writes frames to video file via ffmpeg pipe.

    ponytail: writes go through a bounded queue + dedicated thread so callers
    never block on a slow ffmpeg; when the encoder can't keep up, frames are
    dropped (recording is best-effort, not lossless-guaranteed under load).
    Upgrade path: hardware encoder (hevc_nvenc) or smaller record resolution.
    """
    def __init__(self, queue_size: int = 30):
        self.process = None
        self.written_count = 0
        self._lock = threading.Lock()
        self._log_file = None
        self._queue: queue.Queue = queue.Queue(maxsize=queue_size)
        self._thread: threading.Thread | None = None
        self.dropped = 0

    def _writer_loop(self):
        while True:
            item = self._queue.get()
            if item is None:
                break
            with self._lock:
                if self.process and self.process.stdin:
                    try:
                        self.process.stdin.write(item)
                        self.written_count += 1
                    except Exception as e:
                        print(f"[video] Write error: {e}")
                        break

    def start(self, filepath: str, fps: int, width: int, height: int,
              is_16bit=False, compress=False, quality=19, nvenc12=False, encoder="nvenc"):
        self.stop()
        self.rec_mode = getattr(self, "rec_mode", "gray8")
        self.written_count = 0
        self.dropped = 0
        while not self._queue.empty():
            self._queue.get_nowait()
        in_pix_fmt = 'gray16le' if is_16bit else 'gray'
        cmd = [
            'ffmpeg', '-y',
            '-f', 'rawvideo',
            '-vcodec', 'rawvideo',
            '-s', f'{width}x{height}',
            '-pix_fmt', in_pix_fmt,
            '-r', str(fps),
            '-i', '-',
        ]
        if compress:
            if encoder == "nvenc":
                if is_16bit and nvenc12:
                    # try true 12-bit path: gray16 → p010le on nvenc
                    cmd.extend([
                        '-c:v', 'hevc_nvenc', '-preset', 'p6', '-tune', 'hq',
                        '-rc', 'vbr', '-cq', str(int(quality)),
                        '-b:v', '0', '-spatial_aq', '1', '-temporal_aq', '1',
                        '-pix_fmt', 'p010le'
                    ])
                else:
                    cmd.extend([
                        '-c:v', 'hevc_nvenc', '-preset', 'p6', '-tune', 'hq',
                        '-rc', 'vbr', '-cq', str(int(quality)),
                        '-b:v', '0', '-spatial_aq', '1', '-temporal_aq', '1',
                        '-pix_fmt', 'nv12'
                    ])
            elif is_16bit:
                # software fallback: lossless-ish x264 on 16-bit gray
                cmd.extend(['-c:v', 'libx264', '-preset', 'ultrafast',
                            '-crf', '10', '-pix_fmt', in_pix_fmt])
            else:
                cmd.extend(['-c:v', 'libx264', '-preset', 'veryfast',
                            '-crf', '18', '-pix_fmt', 'yuv420p'])
        else:
            cmd.extend(['-c:v', 'ffv1',
                        '-pix_fmt', in_pix_fmt])
        cmd.append(filepath)

        try:
            self._log_file = open(f"{filepath}.log", "wb")
            self.process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=self._log_file)
        except Exception as e:
            print(f"[video] Failed to start ffmpeg: {e}")
            return
        self._thread = threading.Thread(target=self._writer_loop, daemon=True)
        self._thread.start()

    def write_frame(self, frame):
        """Enqueue frame bytes; drop if the writer is behind."""
        data = frame.tobytes()
        try:
            self._queue.put_nowait(data)
        except queue.Full:
            self.dropped += 1

    def stop(self):
        # Signal the writer thread before closing the pipe
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        with self._lock:
            if self.process:
                try:
                    self.process.stdin.close()
                except Exception:
                    pass
                try:
                    self.process.wait(timeout=10)
                except Exception:
                    self.process.kill()
                self.process = None
            if self._log_file:
                self._log_file.close()
                self._log_file = None
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None