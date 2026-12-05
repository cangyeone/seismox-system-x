"""Collector-owned durable spool, independent of PostgreSQL and the message server.

Only the station synchronizer imports configuration. Acquisition never calls the
central database, even after restarting during an outage. Disabled in SQLite dev mode.
"""

import json
from pathlib import Path
import sqlite3
from .config import settings
from . import db as central


def connect(*, timeout=None):
    if settings.capture_spool:
        return central._connection(
            path=settings.data_dir / "capture.sqlite3",
            timeout=25 if timeout is None else timeout,
        )
    return central.connect(timeout=5 if timeout is None else timeout)


def init_db():
    if not settings.capture_spool:
        return central.init_db()
    schema = Path(__file__).with_name("capture_schema.sql").read_text()
    with connect() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.executescript(schema)
        # Adopt legacy outbox evidence after an additive upgrade. Pins are removed
        # by FK cascade only after the original outbox receives its durable receipt.
        db.execute("""INSERT INTO capture_file_pins(message_id,path)
            SELECT o.id,s.key FROM outbox o,json_each(o.payload,'$.payload.segments') s
            WHERE o.subject='seismicx.waveform.ready' ON CONFLICT DO NOTHING""")


def rows(sql, params=()):
    with connect() as db:
        return [dict(r) for r in db.execute(sql, params).fetchall()]


def state(key, value=None, *, timeout=None):
    if value is not None:
        with connect(timeout=timeout) as db:
            db.execute(
                "INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )
        return value
    found = rows("SELECT value FROM state WHERE key=?", (key,))
    return json.loads(found[0]["value"]) if found else None


def telemetry(key, value):
    # The progress lease is independent of SQLite; skip a busy status write.
    try:
        return state(key, value, timeout=0.2)
    except sqlite3.OperationalError as error:
        if (getattr(error, "sqlite_errorcode", 0) & 0xFF) not in {
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        }:
            raise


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
    # Configuration bridge only; collectors/retention use the last local snapshot.
    from .runtime_settings import snapshot
    from .storage_policy import publish

    config = snapshot()
    publish(
        config["config"]["storage"], config["revision"], configuration=config["config"]
    )
    return len(stations)
