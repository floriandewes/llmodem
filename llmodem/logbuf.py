"""Bounded in-memory log buffer shared by the daemon control plane.

The daemon captures its own application logs here so a TUI (or the future web
UI) can display them over the management API without tailing the log file.
Entries carry a monotonically increasing sequence number so a client can poll
with ``after=<last_seq>`` without duplicates.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Optional


class LogBuffer:
    def __init__(self, maxlen: int = 500) -> None:
        self._lock = threading.Lock()
        self._entries: deque[dict] = deque(maxlen=maxlen)
        self._seq = 0

    def append(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never let logging break the app
            message = str(record.msg)
        with self._lock:
            self._seq += 1
            self._entries.append({
                "seq": self._seq,
                "ts": record.created,
                "level": record.levelname,
                "logger": record.name,
                "message": message,
            })

    def since(self, after: int = 0, limit: int = 500) -> dict:
        with self._lock:
            entries = [e for e in self._entries if e["seq"] > after]
            if limit > 0:
                entries = entries[-limit:]
            return {"entries": entries, "last_seq": self._seq}

    def tail(self, limit: int = 200) -> dict:
        with self._lock:
            entries = list(self._entries)[-limit:] if limit > 0 else []
            return {"entries": entries, "last_seq": self._seq}


class LogBufferHandler(logging.Handler):
    """Logging handler that feeds a :class:`LogBuffer`."""

    def __init__(self, buffer: LogBuffer, level: int = logging.INFO) -> None:
        super().__init__(level=level)
        self.buffer = buffer

    def emit(self, record: logging.LogRecord) -> None:
        self.buffer.append(record)
