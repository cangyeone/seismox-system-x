"""Mirror optional acquisition status without putting spool I/O on HTTP threads."""

import json
import sqlite3
from threading import Event, Thread

from .. import capture_store
from ..config import settings


class CaptureStatus:
    def __init__(self):
        self.snapshot = ({}, None)
        self.stopping = Event()
        Thread(target=self.refresh, name="capture-status", daemon=True).start()

    def refresh(self):
        while not self.stopping.is_set():
            if settings.capture_spool:
                try:
                    with capture_store.connect(timeout=0.2) as db:
                        stations = {
                            row["id"]: dict(row)
                            for row in db.execute(
                                "SELECT id,last_sample,last_received,error FROM stations WHERE last_received IS NOT NULL"
                            )
                        }
                        collector = db.execute(
                            "SELECT value FROM state WHERE key='collector'"
                        ).fetchone()
                    self.snapshot = (stations, json.loads(collector[0]) if collector else None)
                except (OSError, sqlite3.OperationalError, ValueError):
                    # The last committed view can still age naturally against UTC.
                    pass
            self.stopping.wait(2)

    def close(self):
        self.stopping.set()
