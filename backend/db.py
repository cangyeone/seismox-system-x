"""Metadata transaction boundary; PostgreSQL production and SQLite development."""

import json
import sqlite3
import threading
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from .config import settings
from .postgres import STORAGE_ERRORS as PG_ERRORS

STORAGE_ERRORS = (sqlite3.OperationalError, *PG_ERRORS)

# SQLite 3.51.0/3.51.1 has a Unix open/close mutex inversion, fixed in 3.51.2.
# Some macOS Python distributions still bundle it. Only those runtimes serialize
# short metadata transactions; other versions retain normal WAL concurrency.
# https://www.sqlite.org/releaselog/3_51_2.html
_legacy_sqlite_lock = threading.RLock()


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@contextmanager
def connect(*, timeout=30):
    if settings.database_url:
        from .postgres import connection

        with connection(timeout=timeout) as db:
            yield db
        return
    with _connection(timeout=timeout) as db:
        yield db


@contextmanager
def _connection(*, timeout=30, path=None):
    guard = (
        _legacy_sqlite_lock
        if (3, 51, 0) <= sqlite3.sqlite_version_info < (3, 51, 2)
        else nullcontext()
    )
    with guard:
        with _sqlite_connection(timeout=timeout, path=path) as db:
            yield db


@contextmanager
def _sqlite_connection(*, timeout=30, path=None):
    db = sqlite3.connect(
        path or settings.data_dir / "seismicx.sqlite3", timeout=timeout
    )
    db.row_factory = sqlite3.Row
    db.create_function(
        "sx_epoch",
        1,
        lambda value: datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        if value
        else None,
    )
    db.create_function("LEAST", 2, min)
    db.create_function("GREATEST", 2, max)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute(f"PRAGMA busy_timeout={max(0, int(timeout * 1000))}")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def init_db():
    from pathlib import Path

    schema = Path(__file__).with_name("schema.sql").read_text()
    if settings.database_url:
        from .postgres import initialize

        initialize(schema)
        if settings.nats_url:
            from .postgres import install_event_trigger

            install_event_trigger()
    else:
        with connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(schema)


def transaction_lock(db, name):
    """Bounded cross-process serialization only for the named invariant."""
    if getattr(db, "postgres", False):
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(?,0))", (name,))
    elif not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")


def rows(sql, params=()):
    with connect() as db:
        return [dict(row) for row in db.execute(sql, params).fetchall()]


def one(sql, params=()):
    found = rows(sql, params)
    return found[0] if found else None


def state(key, value=None):
    if settings.capture_spool and (
        key in {"collector", "collector-storage"}
        or key.startswith(("collector:shard:", "seedlink-cursor:"))
    ):
        from .capture_store import state as capture_state

        return capture_state(key, value)
    if value is not None:
        with connect() as db:
            db.execute(
                "INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )
        return value
    row = one("SELECT value FROM state WHERE key=?", (key,))
    return json.loads(row["value"]) if row else None


def audit(db, entity, entity_id, before, after, reason):
    db.execute(
        "INSERT INTO audit(entity,entity_id,before_json,after_json,reason,created_at) VALUES (?,?,?,?,?,?)",
        (entity, entity_id, json.dumps(before), json.dumps(after), reason, now()),
    )
