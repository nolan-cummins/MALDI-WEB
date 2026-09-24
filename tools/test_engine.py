"""Repro: ffmpeg pipe with paced writes, like the server worker."""
import sys, time, subprocess
import numpy as np

W, H = 1936, 1216
path = "/tmp/repro_rec.avi"
log = open(path + ".log", "wb")
cmd = ["ffmpeg", "-y", "-f", "rawvideo", "-vcodec", "rawvideo",
       "-s", f"{W}x{H}", "-pix_fmt", "gray", "-r", "30", "-i", "-",
       "-c:v", "ffv1", "-level", "3", "-threads", "0", "-pix_fmt", "gray", path]
p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=log)
frame = np.random.randint(0, 255, (H, W), dtype=np.uint8)
t0 = time.perf_counter()
for i in range(10):
    t1 = time.perf_counter()
    try:
        p.stdin.write(frame.tobytes())
        print(f"write {i}: {(time.perf_counter()-t1)*1000:.1f} ms")
    except Exception as e:
        print(f"write {i}: FAILED {e}")
        break
    time.sleep(0.05)
p.stdin.close()
p.wait(timeout=5)
print(f"total {time.perf_counter()-t0:.2f}s, ffmpeg exit={p.returncode}")
import sys, time, threading
sys.path.insert(0, ".")
import numpy as np, cv2
from app.video import VideoSaver

frame = np.random.randint(0, 255, (1216, 1936), dtype=np.uint8)
saver = VideoSaver()
saver.start("/tmp/test_rec.avi", fps=30, width=1936, height=1216)
t0 = time.perf_counter()
times = []
for i in range(30):
    t1 = time.perf_counter()
    saver.write_frame(frame)
    times.append((time.perf_counter() - t1) * 1000)
saver.stop()
print(f"30 writes: total={time.perf_counter()-t0:.2f}s, per-write ms: min={min(times):.1f} max={max(times):.1f}")