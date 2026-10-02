"""Capture REAL frames off the live camera, for codec benchmarking.

Everything wrong so far came from benchmarking the wrong pixels. `nullsrc` is a
constant pattern that compresses for free; uniform random noise is the
incompressible worst case and is not what a Basler with a light on it sees.
Neither is the truth, and they bracket it so widely that the two produced
opposite conclusions (620 fps vs 214 fps) about the same codec.

This grabs actual frames from the running server so the benchmark measures the
data that will actually be recorded.

Run:  .venv\\Scripts\\python.exe tools\\grab_real_frames.py [count] [out.npy]
"""
import sys
import urllib.request
import json
from pathlib import Path

import numpy as np
import pypylon.pylon as py

ROOT = Path(__file__).resolve().parent.parent
BASE = "http://127.0.0.1:8765"


def get(path, timeout=30):
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        return json.loads(r.read().decode())


def probe_exposure(frames_needed, out):
    """Walk the exposure down until the frame stops being saturated.

    The scene under the camera is blown out at every usable exposure: Mono8
    returns a solid 255 field, which zlib squeezes to 0.004. Benchmarking a
    codec on that is the same mistake as benchmarking `nullsrc` -- it flatters
    every option. A usable frame needs real variance, so the exposure is reduced
    until the histogram actually spreads.
    """
    tl = py.TlFactory.GetInstance()
    dev = tl.EnumerateDevices()[0]
    cam = py.InstantCamera(tl.CreateDevice(dev))
    cam.Open()
    try:
        cam.PixelFormat.Value = "Mono8"
        cam.ExposureAuto.Value = "Off"
        cam.Gain.Value = 0
        cam.Width.Value = 1936
        cam.Height.Value = 442
        cam.AcquisitionFrameRateEnable.Value = True
        cam.AcquisitionFrameRate.Value = 400
        cam.StartGrabbing(py.GrabStrategy_LatestImageOnly)
        conv = py.ImageFormatConverter()
        conv.OutputPixelFormat = py.PixelType_Mono8
        conv.OutputBitAlignment.Value = py.OutputBitAlignment_MsbAligned

        chosen = None
        for exposure in (2000, 1000, 500, 200, 100, 50, 20, 10, 5):
            cam.ExposureTime.Value = exposure
            grab = cam.RetrieveResult(5000, py.TimeoutHandling_ThrowException)
            a = np.asarray(conv.Convert(grab).GetArray())
            spread = float(a.std())
            print(f"  exposure {exposure:>6} us -> mean={a.mean():6.1f} "
                  f"std={spread:5.1f} unique={len(np.unique(a))}")
            if spread > 8.0 and a.max() < 250:
                chosen = exposure
                break
        if chosen is None:
            print("no exposure gave a usable image; the scene is saturated")
            return None

        cam.ExposureTime.Value = chosen
        frames = []
        while len(frames) < frames_needed:
            g = cam.RetrieveResult(5000, py.TimeoutHandling_ThrowException)
            if g.GrabSucceeded():
                frames.append(np.ascontiguousarray(
                    conv.Convert(g).GetArray().astype(np.uint8)))
        return np.stack(frames), chosen
    finally:
        cam.StopGrabbing()
        cam.Close()


def main():
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 600
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "tools" / "real_frames.npy"

    got = probe_exposure(count, out)
    if got is None:
        return 1
    arr, exposure = got
    np.save(out, arr)
    print(f"\nsaved {arr.shape} to {out} at exposure {exposure} us")
    print(f"  mean={arr.mean():.1f} std={arr.std():.1f} "
          f"min={arr.min()} max={arr.max()}")
    # Incompressibility is what decides FFV1's speed, so measure it directly
    # rather than guessing from the histogram. This is the number the two
    # earlier benchmarks got wrong in opposite directions.
    import zlib
    ratios = [len(zlib.compress(a.tobytes(), 1)) / a.nbytes for a in arr[:20]]
    print(f"  zlib-1 ratio: mean={np.mean(ratios):.3f} "
          f"(1.000 = incompressible, 0.500 = half size)")
    print(f"  unique values in a frame: {len(np.unique(arr[0]))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
