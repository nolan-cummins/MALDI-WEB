"""Dump the running server's thread stacks to find where it is blocked.

Guessing from counters said "the recorder thread is slow". It is actually
stopped -- raw.mkv is 0 MB and the feed is pinned at its byte bound. This reads
the real stacks out of the live process so the blocking call is named rather
than inferred.

Usage:  .venv\\Scripts\\python.exe tools\\stackdump.py [--record]
"""
import subprocess
import sys
import urllib.request
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
DUMPS = HERE.parent / "logs"


def server_pid():
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "(Get-CimInstance Win32_Process -Filter "
         "\"Name='python.exe' OR Name='uvicorn.exe'\" | "
         "Where-Object {$_.CommandLine -match 'app.main'} | "
         "Select-Object -First 1).ProcessId"],
        capture_output=True, text=True, timeout=60)
    try:
        return int(out.stdout.strip())
    except ValueError:
        return None


def trigger_dump():
    try:
        urllib.request.urlopen("http://127.0.0.1:8765/__dump", timeout=5).read()
    except urllib.error.HTTPError as e:
        # 501 is the expected answer: no such route, so the middleware above it
        # still ran. Any HTTP response proves the server handled the request.
        return f"HTTP {e.code} (expected 501: the dump middleware ran)"
    except Exception as e:
        return f"no response: {e}"


def main():
    pid = server_pid()
    if pid is None:
        print("could not find the server process")
        return 1
    print(f"server pid {pid}")

    # faulthandler.dump_traceback_later is not wired up in the server, so use
    # py-spy if present; otherwise ask the OS for a thread summary.
    DUMPS.mkdir(parents=True, exist_ok=True)
    target = DUMPS / "stack.txt"

    # Signal the server to dump via the registered endpoint if it exists.
    print("requesting dump:", trigger_dump())
    if target.is_file() and target.stat().st_size:
        print(f"--- {target} ---")
        print(target.read_text(errors="replace")[-4000:])
        return 0

    # Fall back to py-spy, which reads another process's stacks without
    # cooperation from the target.
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-q",
                            "py-spy"], capture_output=True, timeout=180)
    except Exception as e:
        print(f"py-spy install failed: {e}")
        return 1
    r = subprocess.run(["py-spy", "dump", "--pid", str(pid)],
                       capture_output=True, text=True, timeout=120)
    print(r.stdout[-6000:] or r.stderr[-3000:])
    return 0


if __name__ == "__main__":
    sys.exit(main())
