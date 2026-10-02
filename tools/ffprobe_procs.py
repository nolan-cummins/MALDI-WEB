"""Print the FULL ffmpeg command lines the server is running, and their CPU.

The 170-char truncation hid the argument that matters. One ffmpeg sat at 0.0 s
of CPU while its sibling used 18 s, which means it was alive and never
encoding -- and the only way to know WHY is to read the whole command line.

Usage:  .venv\\Scripts\\python.exe tools\\ffprobe_procs.py
"""
import subprocess
import sys


def main():
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
         "ForEach-Object { '{0}|{1}|{2}' -f $_.ProcessId, "
         "[math]::Round($_.UserModeTime/1e7,1), $_.CommandLine }"],
        capture_output=True, text=True, timeout=60)
    rows = [ln for ln in out.stdout.splitlines() if ln.strip()]
    if not rows:
        print("no ffmpeg processes running")
        return 1
    for row in rows:
        pid, cpu, cmd = row.split("|", 2)
        print(f"--- pid {pid}  CPU {cpu}s ---")
        # One argument per line: a single unreadable 400-char line is how the
        # real problem stayed hidden.
        parts = cmd.split(" -")
        for i, p in enumerate(parts):
            prefix = "" if i == 0 else "  -"
            print(f"{prefix}{p}")
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
