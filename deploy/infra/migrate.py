"""Offline SQLite -> PostgreSQL import, preserving IDs, revisions, account and audits.

Source must be a consistent backup with application writers stopped. Destination
must be empty; a failed import rolls back the entire transaction. Source is read-only.
"""

import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from backend.config import settings
from backend.db import init_db, connect
from backend.auth import init_auth

TABLES = (
    "stations",
    "events",
    "picks",
    "audit",
    "jobs",
    "state",
    "waveform_files",
    "archive_offsets",
    "realtime_picks",
    "broadcast_seen",
    "broadcast_notices",
    "broadcast_cache",
    "presentation_tasks",
    "admin_account",
    "admin_sessions",
    "login_failures",
)


def fingerprint(rows):
    return hashlib.sha256(
        json.dumps(
            sorted(
                [json.dumps(dict(r), sort_keys=True, ensure_ascii=False) for r in rows]
            ),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()


def migrate(source):
    if not settings.database_url:
        raise ValueError("PostgreSQL DSN required in private environment")
    init_db()
    init_auth()
    report = {}
    with (
        sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as old,
        connect() as new,
    ):
        old.row_factory = sqlite3.Row
        assert old.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not old.execute("PRAGMA foreign_key_check").fetchall()
        new.execute("SELECT set_config('statement_timeout','0',true)")
        # No message flood from historical migration: baseline notices retain their prior IDs.
        new.execute("ALTER TABLE events DISABLE TRIGGER event_outbox")
        for table in TABLES:
            if new.execute(f"SELECT count(*) FROM {table}").fetchone()[0]:
                raise RuntimeError("Destination must be empty: " + table)
            found = old.execute(f"SELECT * FROM {table}").fetchall()
            if found:
                cols = list(found[0].keys())
                marks = ",".join("?" for _ in cols)
                new.executemany(
                    f"INSERT INTO {table}({','.join(cols)}) VALUES ({marks})",
                    [tuple(row) for row in found],
                )
            actual = new.execute(f"SELECT * FROM {table}").fetchall()
            if fingerprint(found) != fingerprint(actual):
                raise RuntimeError("Row comparison failed: " + table)
            report[table] = {"rows": len(actual), "sha256": fingerprint(actual)}
        for table, key in [("audit", "id"), ("broadcast_notices", "seq")]:
            new.execute(
                f"SELECT setval(pg_get_serial_sequence('{table}','{key}'), GREATEST(COALESCE(MAX({key}),0),1),COALESCE(MAX({key}),0)>0) FROM {table}"
            )
        new.execute("ALTER TABLE events ENABLE TRIGGER event_outbox")
    return {"ok": True, "tables": report, "source_unchanged": True}


def capture(source):
    from backend.capture_store import init_db as initialize, connect as local

    initialize()
    with (
        sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as old,
        local() as new,
    ):
        old.row_factory = sqlite3.Row
        for table in ["stations", "waveform_files", "archive_offsets", "state"]:
            if new.execute(f"SELECT count(*) FROM {table}").fetchone()[0]:
                raise RuntimeError("Capture store must be empty")
            rows = old.execute(f"SELECT * FROM {table}").fetchall()
            if table == "state":
                rows = [
                    r
                    for r in rows
                    if r["key"].startswith(("collector", "seedlink-cursor:"))
                ]
            if rows:
                new.executemany(
                    f"INSERT INTO {table} VALUES ({','.join('?' for _ in rows[0])})",
                    [tuple(r) for r in rows],
                )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("source", type=Path)
    p.add_argument("--report", type=Path, required=True)
    p.add_argument("--capture", action="store_true")
    a = p.parse_args()
    report = migrate(a.source)
    if a.capture:
        capture(a.source)
    a.report.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    a.report.chmod(0o600)
    print(
        json.dumps(
            {
                "ok": True,
                "tables": len(report["tables"]),
                "rows": sum(t["rows"] for t in report["tables"].values()),
            }
        )
    )
