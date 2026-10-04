"""Collector-owned durable spool, independent of PostgreSQL and the message server.

Only the station synchronizer imports configuration. Acquisition never calls the
central database, even after restarting during an outage. Disabled in SQLite dev mode.
"""

import json
from pathlib import Path
from .config import settings
from . import db as central


def connect(*, timeout=5):
    return (
        central._connection(path=settings.data_dir / "capture.sqlite3", timeout=timeout)
        if settings.capture_spool
        else central.connect(timeout=timeout)
    )


def init_db():
    if not settings.capture_spool:
        return central.init_db()
    schema = Path(__file__).with_name("capture_schema.sql").read_text()
    with connect() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.executescript(schema)


def rows(sql, params=()):
    with connect() as db:
        return [dict(r) for r in db.execute(sql, params).fetchall()]


def state(key, value=None):
    if value is not None:
        with connect() as db:
            db.execute(
                "INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )
        return value
    found = rows("SELECT value FROM state WHERE key=?", (key,))
    return json.loads(found[0]["value"]) if found else None


def sync_stations():
    # Called by the bridge, never by collector processes. Commit a complete snapshot.
    stations = central.rows("SELECT * FROM stations")
    with connect() as db:
        db.execute("UPDATE stations SET enabled=0")
        for station in stations:
            keys = list(station)
            updates = ",".join(
                f"{k}=excluded.{k}"
                for k in keys
                if k not in {"id", "last_sample", "last_received", "error"}
            )
            db.execute(
                f"INSERT INTO stations({','.join(keys)}) VALUES ({','.join('?' for _ in keys)}) ON CONFLICT(id) DO UPDATE SET {updates}",
                list(station.values()),
            )
    return len(stations)
