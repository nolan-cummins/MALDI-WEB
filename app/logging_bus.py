"""Structured application log shared by the terminal and Console UI."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import threading
import time

from .state import bus

_MAX_ENTRIES = 1000
_entries: deque[dict] = deque(maxlen=_MAX_ENTRIES)
_lock = threading.Lock()


def log_event(category: str, message: str, level: str = "INFO", **fields) -> dict:
    """Print once, retain a bounded history, and notify Console subscribers."""
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "perf_counter": time.perf_counter(),
        "category": category.upper(),
        "level": level.upper(),
        "message": str(message),
        "fields": fields,
    }
    suffix = f" {fields}" if fields else ""
    print(f"[{entry['category']}] {message}{suffix}", flush=True)
    with _lock:
        _entries.append(entry)
    bus.emit("log", entry)
    return entry


def log_history(limit: int = 250) -> list[dict]:
    with _lock:
        return list(_entries)[-max(1, min(int(limit), _MAX_ENTRIES)):]


def log_clear() -> None:
    with _lock:
        _entries.clear()
