"""Unit checks for the camera gain/exposure unit conversions.

The whole point of normalizing gain to a percent is that the operator never
sees hardware units, and that only holds if the mapping is correct at the ends
and survives a round trip. These run without a camera: the converters are pure
functions precisely so the mapping is testable on a machine with no Basler
attached.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.camera import (gain_pct_to_hw, gain_hw_to_pct, expo_ms_to_us, expo_us_to_ms)

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


# The hardware ranges these have to survive. 0-48 is the Basler in the lab;
# 0-255 and 0-100 are the other two that show up in practice. A mapping that
# only works for one of them is the bug this whole change exists to remove.
RANGES = [(0, 48), (0, 255), (0, 100), (1, 48), (2, 100)]

print("gain: endpoints land exactly on the device limits")
for lo, hi in RANGES:
    check(f"{lo}-{hi}: 0% -> {lo}", gain_pct_to_hw(0, lo, hi) == lo, gain_pct_to_hw(0, lo, hi))
    check(f"{lo}-{hi}: 100% -> {hi}", gain_pct_to_hw(100, lo, hi) == hi, gain_pct_to_hw(100, lo, hi))

print("\ngain: 50% is the midpoint, to within one hardware step")
# Gain nodes are integers, so a range whose midpoint is a half-integer (0-255 ->
# 127.5, 1-48 -> 24.5) cannot represent exactly 50%. That is a property of the
# device, not of the mapping, so the check is "within one hardware step" rather
# than "exactly equal" -- otherwise the test would demand something no integer
# gain value can satisfy.
for lo, hi in RANGES:
    mid = gain_pct_to_hw(50, lo, hi)
    check(f"{lo}-{hi}: 50% -> {(lo + hi) / 2:g}", abs(mid - (lo + hi) / 2) <= 0.5, mid)

print("\ngain: round trip pct -> hw -> pct")
for lo, hi in RANGES:
    # One hardware step, expressed as a percentage, is the most an integer gain
    # node can be off by. For the lab camera's 0-48 range that is ~2.1%, which
    # is why a fixed 0.5% tolerance here would be wrong rather than strict. The
    # extra 0.05 is the reported value being rounded to one decimal, which is
    # the resolution the UI actually shows.
    lsb_pct = 100.0 / (hi - lo)
    for pct in (0, 12.5, 25, 50, 75, 87.5, 100):
        got = gain_hw_to_pct(gain_pct_to_hw(pct, lo, hi), lo, hi)
        check(f"{lo}-{hi}: {pct}% survives", abs(got - pct) <= lsb_pct / 2 + 0.05 + 1e-9,
              f"got {got}, one step = {lsb_pct:.2f}%")

print("\ngain: the value is always inside the device range")
for lo, hi in RANGES:
    for pct in range(-20, 121):
        hw = gain_pct_to_hw(pct, lo, hi)
        if not (lo <= hw <= hi):
            check(f"{lo}-{hi}: {pct}% -> {hw} in range", False, f"got {hw}")
            break
    else:
        check(f"{lo}-{hi}: all percents -20..120 clamp into range", True)

print("\ngain: degenerate range does not divide by zero")
check("hi == lo returns lo, no ZeroDivisionError", gain_pct_to_hw(50, 10, 10) == 10)
check("hw->pct with hi == lo is 0.0", gain_hw_to_pct(10, 10, 10) == 0.0)
check("inverted range (hi < lo) is safe", gain_pct_to_hw(50, 100, 10) == 100)

print("\ngain: the reported percent never lies about the applied value")
for lo, hi in RANGES:
    for hw in range(int(lo), int(hi) + 1):
        pct = gain_hw_to_pct(hw, lo, hi)
        if not (0.0 <= pct <= 100.0):
            check(f"{lo}-{hi}: hw {hw} -> pct {pct} in 0..100", False)
            break
    else:
        check(f"{lo}-{hi}: every hw unit maps to a pct in 0..100", True)

print("\nexposure: ms <-> us round trip")
for us in (19, 100, 1000, 20_000, 33_333, 250_000, 1_000_000, 10_000_000):
    ms = expo_us_to_ms(us)
    back = expo_ms_to_us(ms, 19, 10_000_000)
    check(f"{us}us -> {ms}ms -> {back}us", back == us, f"got {back}")

print("\nexposure: the device minimum is representable")
# 19us is 0.019ms. Coarser rounding would collapse this to 0.0 and then to
# 0us, which the camera clamps back up to its own minimum anyway -- so the
# control would show a value the device never had.
check("19us -> 0.019ms (not rounded to 0)", expo_us_to_ms(19) == 0.019, expo_us_to_ms(19))
check("0.019ms -> 19us", expo_ms_to_us(0.019, 19, 10_000_000) == 19)

print("\nexposure: clamping against device limits")
check("0.001ms clamps up to the 19us floor", expo_ms_to_us(0.001, 19, 10_000_000) == 19)
check("99999ms clamps down to the 10s ceiling", expo_ms_to_us(99_999, 19, 10_000_000) == 10_000_000)
check("0.1ms -> 100us (the old default)", expo_ms_to_us(0.1, 19, 10_000_000) == 100)

print("\nexposure: reported ms is always inside the reported range")
lo_ms, hi_ms = expo_us_to_ms(19), expo_us_to_ms(10_000_000)
check(f"range is {lo_ms}-{hi_ms} ms", (lo_ms, hi_ms) == (0.019, 10000.0), f"got {lo_ms}-{hi_ms}")
for ms in [i / 1000 for i in range(0, 12_000_000, 99991)]:
    got = expo_us_to_ms(expo_ms_to_us(ms, 19, 10_000_000))
    if not (lo_ms <= got <= hi_ms):
        check(f"{ms}ms stays in range", False, f"got {got}")
        break
else:
    check("sampled exposures all stay inside the device range", True)

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    for f in FAIL:
        print(f"  FAILED: {f}")
    sys.exit(1)
