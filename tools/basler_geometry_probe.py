"""One-shot hardware probe: is Width writable once grabbing stops, and is Inc 2?

Run only with the app's camera stopped -- pylon gives exclusive device access,
so this fails if the server still holds it open.
"""
import time

from pypylon import pylon

py = pylon
tl = py.TlFactory.GetInstance()
devs = tl.EnumerateDevices()
print("devices:", [d.GetFriendlyName() for d in devs])
cam = py.InstantCamera(tl.CreateDevice(devs[0]))
cam.Open()
try:
    for n in ("Width", "Height"):
        node = getattr(cam, n)
        print(f"{n}: Inc={getattr(node, 'Inc', '?')} Min={node.Min} "
              f"Max={node.Max} Val={node.Value}")

    cam.StartGrabbing(py.GrabStrategy_LatestImageOnly)
    time.sleep(0.5)

    w = cam.Width
    try:
        print("IsWritable(streaming) =", w.IsWritable())
    except Exception as e:
        print("IsWritable(streaming) raised:", e)
    try:
        w.SetValue(1280)
        print("streaming write OK ->", cam.Width.Value)
    except Exception as e:
        print("streaming write REFUSED:", type(e).__name__, str(e)[:80])

    cam.StopGrabbing()
    time.sleep(0.2)
    try:
        print("IsWritable(stopped) =", cam.Width.IsWritable())
    except Exception as e:
        print("IsWritable(stopped) raised:", e)

    # The real sequence MALDI uses, including the Inc snap.
    inc = int(getattr(cam.Width, "Inc", 2))
    for ask in (1280, 1281):          # even, then odd
        target = int(ask // inc) * inc
        try:
            cam.Width.SetValue(target)
            print(f"stopped write ask={ask} -> target={target} "
                  f"got={cam.Width.Value}")
        except Exception as e:
            print(f"stopped write ask={ask} REFUSED:", type(e).__name__,
                  str(e)[:80])
finally:
    cam.Close()
    print("closed")