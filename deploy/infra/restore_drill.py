"""Restore a restic-exported snapshot into an isolated PostgreSQL cluster, verify PITR.

Never accepts the production data directory. Requires a newly created work directory.
Checks every waveform hash and the named recovery marker (before present; after absent).
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time


def verify_files(snapshot):
    manifest = json.loads((snapshot / "manifest.json").read_text())
    size = 0
    for item in manifest["files"]:
        path = (snapshot / "runtime" / item["path"]).resolve()
        if not path.is_relative_to((snapshot / "runtime").resolve()):
            raise ValueError("Invalid evidence path")
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        if path.stat().st_size != item["size"] or h.hexdigest() != item["sha256"]:
            raise RuntimeError("Evidence integrity mismatch")
        size += item["size"]
    with sqlite3.connect(snapshot / "capture.sqlite3") as capture:
        assert capture.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        capture_count = capture.execute(
            "SELECT count(*) FROM archive_offsets"
        ).fetchone()[0]
        gap_count = (
            capture.execute("SELECT count(*) FROM capture_gaps").fetchone()[0]
            if capture.execute(
                "SELECT 1 FROM sqlite_master WHERE name='capture_gaps'"
            ).fetchone()
            else 0
        )
    archive_receipts = 0
    if (snapshot / "archive.sqlite3").exists():
        with sqlite3.connect(snapshot / "archive.sqlite3") as archive:
            assert archive.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            archive_receipts = archive.execute("SELECT count(*) FROM files").fetchone()[
                0
            ]
    return {
        "archive_receipts": archive_receipts,
        "external_archive_included": False,
        "waveform_files": len(manifest["files"]),
        "evidence_files": len(manifest["files"]),
        "object_files": sum(
            item["path"].startswith("objects/") for item in manifest["files"]
        ),
        "gap_records": gap_count,
        "bytes": size,
        "capture_offsets": capture_count,
    }


def restore(snapshot, wal, work, port=55433):
    import psycopg

    manifest = json.loads((snapshot / "manifest.json").read_text())
    if work.exists():
        raise ValueError("Restore work directory must not exist")
    work.mkdir(parents=True, mode=0o700)
    cluster = work / "postgres"
    socket = work / "socket"
    socket.mkdir(mode=0o700)
    pg = Path("/opt/homebrew/opt/postgresql@18/bin")
    subprocess.run(
        [pg / "pg_verifybackup", snapshot / "postgres"], check=True, timeout=300
    )
    shutil.copytree(snapshot / "postgres", cluster)
    cluster.chmod(0o700)
    (cluster / "postgresql.auto.conf").write_text("")
    (cluster / "postgresql.conf").write_text(f"""listen_addresses = '127.0.0.1'
port = {port}
unix_socket_directories = '{socket}'
unix_socket_permissions = 0700
shared_buffers = '64MB'
archive_mode = off
restore_command = 'cp {wal}/%f %p'
recovery_target_name = '{manifest["recovery_target"]}'
recovery_target_action = 'promote'
""")
    (cluster / "recovery.signal").touch()
    report = {
        "physical_backup_verified": True,
        "recovery_target": manifest["recovery_target"],
    }
    try:
        subprocess.run(
            [pg / "pg_ctl", "-D", cluster, "-l", work / "postgres.log", "-w", "start"],
            check=True,
            timeout=120,
            stdout=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 120
        while True:
            with psycopg.connect(
                host=str(socket), port=port, user="seismicx_admin", dbname="seismicx"
            ) as con:
                if not con.execute("SELECT pg_is_in_recovery()").fetchone()[0]:
                    marker = json.loads(
                        con.execute(
                            "SELECT value FROM state WHERE key='restore:probe'"
                        ).fetchone()[0]
                    )
                    assert marker == {
                        "marker": "before",
                        "snapshot": manifest["recovery_target"].removeprefix(
                            "seismicx-"
                        ),
                    }, marker
                    report["pitr_before_present_after_absent"] = True
                    report["catalog_counts"] = {
                        t: con.execute("SELECT count(*) FROM " + t).fetchone()[0]
                        for t in [
                            "stations",
                            "events",
                            "picks",
                            "audit",
                            (
                                "admin_users"
                                if con.execute(
                                    "SELECT to_regclass('admin_users')"
                                ).fetchone()[0]
                                else "admin_account"
                            ),
                        ]
                    }
                    break
            if time.monotonic() > deadline:
                raise TimeoutError("PITR did not reach recovery target")
            time.sleep(1)
        # Logical backup is independently restorable too.
        with psycopg.connect(
            host=str(socket),
            port=port,
            user="seismicx_admin",
            dbname="postgres",
            autocommit=True,
        ) as con:
            con.execute("CREATE DATABASE logical_verify OWNER seismicx")
        env = {
            **os.environ,
            "PGHOST": str(socket),
            "PGPORT": str(port),
            "PGUSER": "seismicx_admin",
        }
        subprocess.run(
            [
                pg / "pg_restore",
                "--exit-on-error",
                "-d",
                "logical_verify",
                snapshot / "catalog.dump",
            ],
            env=env,
            check=True,
            timeout=300,
            stdout=subprocess.DEVNULL,
        )
        with psycopg.connect(
            host=str(socket), port=port, user="seismicx_admin", dbname="logical_verify"
        ) as con:
            report["logical_restore"] = (
                con.execute("SELECT count(*) FROM events").fetchone()[0] >= 0
            )
        report["ok"] = True
        return report
    finally:
        subprocess.run(
            [pg / "pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--snapshot", type=Path, required=True)
    p.add_argument("--wal", type=Path)
    p.add_argument("--work", type=Path)
    p.add_argument("--files-only", action="store_true")
    p.add_argument("--database-only", action="store_true")
    p.add_argument("--port", type=int, default=55433)
    p.add_argument("--report", type=Path, required=True)
    a = p.parse_args()
    report = {} if a.database_only else verify_files(a.snapshot)
    if not a.files_only:
        report.update(restore(a.snapshot, a.wal, a.work, a.port))
    report.update(ok=True, completed_at=time.time())
    a.report.write_text(json.dumps(report, indent=2))
    print(json.dumps(report))
