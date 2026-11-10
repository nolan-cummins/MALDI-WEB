"""Session Alignment Utility: Aligns decoupled `data_frames.csv` and `data_hardware.csv`.

Uses monotonic `perf_counter_ns` (or timestamp) to perform:
  1. Nearest-neighbor join (coarse or fine)
  2. Interpolation of 100 Hz hardware dynamics (e.g. pressure curves) onto video frames
  3. Time-offset alignment and export of synchronized analysis datasets
"""
from __future__ import annotations

import argparse
import bisect
import csv
import sys
from pathlib import Path

try:
    import pandas as pd
    _HAVE_PANDAS = True
except ImportError:
    _HAVE_PANDAS = False


def align_session_stdlib(session_dir: str | Path, tolerance_ms: float = 20.0, output_name: str = "data_aligned.csv"):
    session_path = Path(session_dir)
    frames_csv = session_path / "data_frames.csv"
    hw_csv = session_path / "data_hardware.csv"

    if not frames_csv.exists() and (session_path / "data.csv").exists():
        frames_csv = session_path / "data.csv"

    if not frames_csv.exists():
        raise FileNotFoundError(f"Frames CSV not found in {session_dir}")
    if not hw_csv.exists():
        raise FileNotFoundError(f"Hardware CSV (data_hardware.csv) not found in {session_dir}")

    with open(frames_csv, newline="", encoding="utf-8") as f:
        frames = list(csv.DictReader(f))
    with open(hw_csv, newline="", encoding="utf-8") as f:
        hw = list(csv.DictReader(f))

    print(f"[align] Loaded {len(frames)} frame rows and {len(hw)} hardware rows (using stdlib engine).")

    hw_times = [int(h["perf_counter_ns"]) for h in hw]
    tolerance_ns = int(tolerance_ms * 1e6)

    aligned_rows = []
    for f_row in frames:
        f_perf = int(f_row["perf_counter_ns"])
        pos = bisect.bisect_left(hw_times, f_perf)
        best_hw = None
        best_diff = float("inf")

        # Check candidate at pos - 1, pos, pos + 1
        for candidate_idx in (pos - 1, pos, pos + 1):
            if 0 <= candidate_idx < len(hw_times):
                diff = abs(hw_times[candidate_idx] - f_perf)
                if diff < best_diff:
                    best_diff = diff
                    best_hw = hw[candidate_idx]

        combined = dict(f_row)
        if best_hw is not None and best_diff <= tolerance_ns:
            for k, v in best_hw.items():
                if k not in combined:
                    combined[k] = v
                else:
                    combined[f"{k}_hw"] = v
        else:
            if best_hw is not None:
                for k in best_hw.keys():
                    key = k if k not in combined else f"{k}_hw"
                    combined[key] = ""

        aligned_rows.append(combined)

    out_path = session_path / output_name
    if aligned_rows:
        fieldnames = list(aligned_rows[0].keys())
        with open(out_path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore", restval="")
            w.writeheader()
            w.writerows(aligned_rows)

    print(f"[align] Saved aligned dataset ({len(aligned_rows)} rows) to: {out_path}")
    return aligned_rows


def align_session(session_dir: str | Path, tolerance_ms: float = 20.0, output_name: str = "data_aligned.csv"):
    if not _HAVE_PANDAS:
        return align_session_stdlib(session_dir, tolerance_ms, output_name)

    session_path = Path(session_dir)
    frames_csv = session_path / "data_frames.csv"
    hw_csv = session_path / "data_hardware.csv"

    if not frames_csv.exists() and (session_path / "data.csv").exists():
        frames_csv = session_path / "data.csv"

    if not frames_csv.exists():
        raise FileNotFoundError(f"Frames CSV not found in {session_dir}")
    if not hw_csv.exists():
        raise FileNotFoundError(f"Hardware CSV (data_hardware.csv) not found in {session_dir}")

    df_frames = pd.read_csv(frames_csv)
    df_hw = pd.read_csv(hw_csv)

    print(f"[align] Loaded {len(df_frames)} frame rows and {len(df_hw)} hardware rows (pandas merge_asof).")

    df_frames = df_frames.sort_values("perf_counter_ns").reset_index(drop=True)
    df_hw = df_hw.sort_values("perf_counter_ns").reset_index(drop=True)

    tolerance_ns = int(tolerance_ms * 1e6)
    aligned = pd.merge_asof(
        df_frames,
        df_hw,
        on="perf_counter_ns",
        direction="nearest",
        suffixes=("", "_hw"),
        tolerance=tolerance_ns
    )

    out_path = session_path / output_name
    aligned.to_csv(out_path, index=False)
    print(f"[align] Saved aligned dataset ({len(aligned)} rows) to: {out_path}")
    return aligned


def main():
    parser = argparse.ArgumentParser(description="Align decoupled data_frames.csv and data_hardware.csv")
    parser.add_argument("session", help="Path to recording session directory")
    parser.add_argument("--tolerance-ms", type=float, default=20.0, help="Max match tolerance in ms (default: 20ms)")
    parser.add_argument("--output", default="data_aligned.csv", help="Output CSV filename")
    args = parser.parse_args()

    align_session(args.session, tolerance_ms=args.tolerance_ms, output_name=args.output)


if __name__ == "__main__":
    main()
