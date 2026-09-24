"""Generate a black/white blinking test clip for MALDI-WEB."""
import numpy as np
import cv2
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "assets" / "test_clip.avi"
W, H = 640, 480
FPS = 30
DURATION = 10  # seconds
BLINK_FRAMES = FPS  # 1 Hz blink

def main():
    out_dir = OUT.parent
    out_dir.mkdir(exist_ok=True)

    fourcc = cv2.VideoWriter_fourcc(*"MJPG")
    writer = cv2.VideoWriter(str(OUT), fourcc, FPS, (W, H), isColor=True)
    if not writer.isOpened():
        print("Failed to open VideoWriter", file=sys.stderr)
        return 1

    total = FPS * DURATION
    for i in range(total):
        phase = (i // BLINK_FRAMES) % 2
        if phase == 0:
            frame = np.full((H, W, 3), 200, dtype=np.uint8)
        else:
            frame = np.full((H, W, 3), 30, dtype=np.uint8)

        # Grid overlay
        color = (0, 180, 255) if phase == 0 else (0, 100, 200)
        for x in range(0, W, 40):
            cv2.line(frame, (x, 0), (x, H), color, 1)
        for y in range(0, H, 40):
            cv2.line(frame, (0, y), (W, y), color, 1)

        # Timestamp
        cv2.putText(frame, f"frame {i}/{total}", (20, 40),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 200, 255), 2)

        writer.write(frame)

    writer.release()
    print(f"Wrote {total} frames to {OUT}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
