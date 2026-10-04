"""Bounded, best-effort local diagnostics. Never accept arbitrary request payloads."""

import atexit
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import threading
import time


class PrivateRotatingHandler(RotatingFileHandler):
    def _open(self):
        fd = os.open(self.baseFilename, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        return os.fdopen(fd, "a", encoding="utf-8")


class EventJournal:
    """A slow/full disk must not block an HTTP request or recovery decision."""

    def __init__(self, folder, name, capacity=2048, max_bytes=8 * 1024**2):
        self.queue = queue.Queue(capacity)
        self.dropped = 0
        self.folder, self.name, self.max_bytes = Path(folder), name, max_bytes
        self.thread = threading.Thread(target=self._write, daemon=True)
        self.thread.start()

    def emit(self, event):
        try:
            self.queue.put_nowait({"time": time.time(), "pid": os.getpid(), **event})
        except queue.Full:
            self.dropped += 1

    def _write(self):
        handler = None
        while True:
            value = self.queue.get()
            try:
                if value is None:
                    return
                if handler is None:
                    self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
                    path = self.folder / (self.name + ".jsonl")
                    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
                    os.close(fd)
                    handler = PrivateRotatingHandler(
                        path, maxBytes=self.max_bytes, backupCount=3
                    )

                    # logging's default error printer may echo a record. Keep failures local.
                    def failed(record):
                        self.dropped += 1

                    handler.handleError = failed
                value["dropped_before"] = self.dropped
                record = logging.LogRecord(
                    self.name,
                    logging.INFO,
                    "",
                    0,
                    json.dumps(value, ensure_ascii=False),
                    (),
                    None,
                )
                handler.handle(record)
            except (OSError, ValueError):
                self.dropped += 1
            finally:
                self.queue.task_done()
                if value is None and handler:
                    handler.close()

    def close(self):
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            return
        self.thread.join(timeout=0.5)


_journals = {}
_lock = threading.Lock()


def journal(name):
    from .config import settings

    key = (str(settings.data_dir), name)
    with _lock:
        if key not in _journals:
            item = EventJournal(settings.data_dir / "diagnostics", name)
            _journals[key] = item
            atexit.register(item.close)
        return _journals[key]
