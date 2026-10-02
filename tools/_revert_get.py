"""Temporarily restore the BUGGY RamSpool.get() to prove the check catches it.

A test that passes on the fix but would also pass on the bug is not a test. This
rewrites get() to the version that timed out and returned None on an empty ring
-- the exact behaviour that killed the raw feeder -- runs the check, expects it
to FAIL, then puts the fixed version back.

Run:  .venv\\Scripts\\python.exe tools\\_revert_get.py
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VIDEO = ROOT / "app" / "video.py"

BAD = '''    def get(self, timeout: float = 0.25):
        """BUGGY VERSION, restored only to prove the check detects it."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while not self._buf:
                if self._closed:
                    return None
                if time.monotonic() >= deadline:
                    return None
                self._cv.wait(0.05)
            data = bytes(self._buf.popleft())
            self._bytes -= self.frame_bytes
            self._n_out += 1
            return data
'''


def main():
    original = VIDEO.read_text(encoding="utf-8")
    # Scope the search to the RamSpool CLASS. FrameSpool.get() appears earlier
    # in the file, and an unscoped index() silently replaced the disk spool's
    # method -- which deleted RamSpool outright and made the check fail to
    # import for the wrong reason.
    cls = original.index("class RamSpool:")
    start = original.index('    def get(self, timeout: float = 0.25):', cls)
    end = original.index('    def close(self):', start)
    try:
        VIDEO.write_text(original[:start] + BAD + "\n" + original[end:],
                         encoding="utf-8")
        r = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "ram_spool_check.py")],
            capture_output=True, text=True, timeout=300)
        out = r.stdout + ("\n--- stderr ---\n" + r.stderr if r.stderr.strip() else "")
        failed = [ln for ln in out.splitlines() if ln.startswith("FAIL")]
        print(f"with the buggy get(): exit={r.returncode}, "
              f"{len(failed)} check(s) failed")
        if not failed:
            print("---- full output ----")
            print(out[-3000:])
        for ln in failed:
            print("   ", ln)
        if not failed:
            print("!! the check does NOT detect the bug it was written for")
            return 1
        print("\nOK: the check fails on the bug, so it is a real test.")
        return 0
    finally:
        VIDEO.write_text(original, encoding="utf-8")
        print("(fixed version restored)")


if __name__ == "__main__":
    sys.exit(main())
