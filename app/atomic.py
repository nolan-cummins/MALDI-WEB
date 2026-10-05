"""Atomic file replacement that survives Windows' sharing rules.

`os.replace` is atomic on POSIX, but on Windows it raises PermissionError
(WinError 5 / 32) when the destination is momentarily open elsewhere: an
antivirus scan, OneDrive/indexer, an editor, or a concurrent reader. A fixed
`.tmp` name also lets two overlapping saves clobber each other. So: write to a
unique temp file in the same directory, serialize writers per destination, and
retry the replace briefly before giving up.
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
from pathlib import Path

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()

_RETRIES = 12
_DELAY_S = 0.05


def _lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def replace_with_retry(src: Path, dst: Path) -> None:
    for attempt in range(_RETRIES):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == _RETRIES - 1:
                raise
            time.sleep(_DELAY_S * (attempt + 1))


def atomic_write(path, write, *, mode: str = "w", encoding: str | None = "utf-8",
                 newline: str | None = None) -> None:
    """Call `write(fileobj)` on a unique temp file, then swap it over `path`."""
    path = Path(path)
    with _lock_for(path):
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        tmp = Path(tmp_name)
        try:
            kwargs = {} if "b" in mode else {"encoding": encoding, "newline": newline}
            with os.fdopen(fd, mode, **kwargs) as f:
                write(f)
            replace_with_retry(tmp, path)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise


def atomic_write_text(path, text: str) -> None:
    atomic_write(path, lambda f: f.write(text))
