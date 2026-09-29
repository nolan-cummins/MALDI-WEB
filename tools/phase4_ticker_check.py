#!/usr/bin/env python
"""P4 display-ticker regression checks.

The ticker drives MJPEG delivery. A bug in it is invisible from the browser --
the page just stops updating -- so these checks pin the properties that matter:

  1. The ticker publishes a JPEG once a frame exists (catches the
     UnboundLocalError that killed the thread on its first tick).
  2. The thread stays alive across many ticks.
  3. A failing encode does not terminate the thread.
  4. It stops when the last consumer leaves and restarts for the next one.
  5. It publishes at the display rate, not the source rate.
"""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from app import state

PASS, FAIL = [], []


def check(name, cond, info=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'ok' if cond else 'FAIL'}: {name}" + (f" {info}" if info and not cond else ""))


def frame(seed=0):
    img = np.zeros((32, 48, 3), np.uint8)
    img[:, :] = seed % 255
    return img


def main():
    state._display_jpeg = None
    state._display_jpeg_version = 0
    state._last_encoded_frame = None
    state._display_stop.clear()
    state._display_thread = None

    # 1 + 2: publishes, and survives
    state.register_frame_consumer()
    time.sleep(0.05)
    state.update_latest_frame(frame(1))
    time.sleep(0.25)
    data, version = state.get_display_snapshot()
    check("ticker publishes a jpeg", data is not None and len(data) > 100)
    check("version advances on encode", version >= 1, f"version={version}")
    check("ticker thread alive", state._display_thread is not None and state._display_thread.is_alive())

    time.sleep(0.4)
    check("ticker survives many ticks", state._display_thread.is_alive())

    # 3: a failing encode must not end the thread
    original = state._encode_display_jpeg
    state._encode_display_jpeg = lambda f: (_ for _ in ()).throw(RuntimeError("boom"))
    state._last_encoded_frame = None
    state.update_latest_frame(frame(2))
    time.sleep(0.3)
    check("failed encode does not kill ticker", state._display_thread.is_alive())
    state._encode_display_jpeg = original

    # 5: rate is the display rate, not the source rate.
    # The source must keep producing *during* the measurement window -- the
    # identity check correctly skips re-encoding an unchanged frame, so a source
    # that stops early yields one encode, not 30.
    state._last_encoded_frame = None
    stop = threading.Event()
    counter = [0]

    def produce():
        while not stop.is_set():
            counter[0] += 1
            state.update_latest_frame(frame(counter[0]))
            time.sleep(0.01)  # ~100 Hz source

    producer = threading.Thread(target=produce, daemon=True)
    producer.start()
    time.sleep(0.15)
    v0 = state.get_display_snapshot()[1]
    time.sleep(1.0)
    v1 = state.get_display_snapshot()[1]
    stop.set()
    producer.join(timeout=2)
    encodes = v1 - v0
    check(
        "publishes near display rate, not source rate",
        20 <= encodes <= 40,
        f"{encodes} encodes in 1.0s from a ~{counter[0]} Hz source (display target 30 Hz)",
    )
    check("source ran faster than display", counter[0] > encodes * 1.5,
          f"source={counter[0]} encodes={encodes}")

    # 4: stops on last release, restarts on next register
    state._release_frame_consumer()
    time.sleep(0.2)
    check("ticker stops when no consumers",
          state._display_thread is None or not state._display_thread.is_alive())
    check("consumer count returns to zero", state.frame_consumer_count() == 0)

    state.register_frame_consumer()
    time.sleep(0.15)
    check("ticker restarts for a new consumer", state._display_thread.is_alive())
    state._release_frame_consumer()

    print()
    if FAIL:
        print(f"{len(PASS)} passed, {len(FAIL)} FAILED: {', '.join(FAIL)}")
        sys.exit(1)
    print(f"all {len(PASS)} ticker checks passed")


if __name__ == "__main__":
    main()
