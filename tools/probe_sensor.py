"""What does the sensor actually return right now?

Mono8 came back as a solid 255 field at every exposure from 2 ms to 60 ms,
which would compress to almost nothing and make any codec benchmark meaningless
in the optimistic direction. That has to be understood before it is used as a
data source, so this probes the raw 12-bit data and the Mono8 conversion
separately.

Run:  .venv\\Scripts\\python.exe tools\\probe_sensor.py
"""
import sys
from pathlib import Path

import numpy as np
import pypylon.pylon as py

ROOT = Path(__file__).resolve().parent.parent


def probe(pixfmt, exposure, gain=0.0, n=3):
    tl = py.TlFactory.GetInstance()
    dev = tl.EnumerateDevices()[0]
    cam = py.InstantCamera(tl.CreateDevice(dev))
    cam.Open()
    try:
        cam.PixelFormat.Value = pixfmt
        cam.ExposureAuto.Value = "Off"
        cam.Gain.Value = gain
        cam.ExposureTime.Value = exposure
        cam.Width.Value = 1936
        cam.Height.Value = 442
        cam.StartGrabbing(py.GrabStrategy_LatestImageOnly)
        conv = py.ImageFormatConverter()
        conv.OutputPixelFormat = (py.PixelType_Mono12 if "12" in pixfmt
                                  else py.PixelType_Mono8)
        conv.OutputBitAlignment.Value = py.OutputBitAlignment_MsbAligned
        rows = []
        for _ in range(n):
            g = cam.RetrieveResult(5000, py.TimeoutHandling_ThrowException)
            rows.append(np.asarray(conv.Convert(g).GetArray()))
        cam.StopGrabbing()
        return rows
    finally:
        cam.Close()


def main():
    for pixfmt in ("Mono12", "Mono8"):
        for exposure in (2000, 20000, 100000):
            try:
                rows = probe(pixfmt, exposure)
            except Exception as e:
                print(f"{pixfmt:7s} exp={exposure:>6}  FAILED {e}")
                continue
            a = rows[-1]
            print(f"{pixfmt:7s} exp={exposure:>6}  shape={a.shape} "
                  f"dtype={a.dtype} min={a.min()} max={a.max()} "
                  f"mean={a.mean():.1f} std={a.std():.1f} "
                  f"unique={len(np.unique(a))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
