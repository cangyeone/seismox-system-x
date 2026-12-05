"""Consistent PostgreSQL/capture/config backups with hard-linked waveform evidence.

Run prepare on the source. Transfer the private snapshot into an encrypted off-host
restic repository; only confirmed snapshots may be released. No automatic DB rollback.
"""

import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time


def status(root, name, ok, **extra):
    path = root / "runtime" / name
    old = {}
    if path.exists():
        old = json.loads(path.read_text())
    value = {**old, "ok": ok, "checked_at": time.time(), **extra}
    if ok:
        value["last_success"] = time.time()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value))
    tmp.chmod(0o600)
    tmp.replace(path)


def command(args, **kw):
    subprocess.run([str(a) for a in args], check=True, timeout=1800, **kw)


def prepare(root):
    # One preparation per volume, even after an offsite SSH caller disconnects.
    with (root / "infra/backup-prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _prepare(root)


def _prepare(root):
    parent = os.getppid()
    deadline = time.monotonic() + 90 * 60

    def check_preparation():
        if parent > 1 and os.getppid() != parent:
            raise RuntimeError("The backup launcher disconnected")
        if time.monotonic() > deadline:
            raise TimeoutError("Source backup preparation exceeded 90 minutes")

    folder = root / "infra/snapshots" / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    folder.mkdir(parents=True, mode=0o700)
    pg = Path("/opt/homebrew/opt/postgresql@18/bin")
    socket = root / "infra/socket"
    env = {
        **os.environ,
        "PGHOST": str(socket),
        "PGPORT": "55432",
        "PGUSER": "seismicx_admin",
        "PGDATABASE": "seismicx",
    }
    try:
        from dotenv import dotenv_values

        application = dotenv_values(root / "app/.env")
        object_root = application.get("SEISMICX_OBJECT_ROOT")
        if application.get("SEISMICX_OBJECT_BACKEND", "local") != "local" or (
            object_root
            and Path(object_root).resolve() != (root / "runtime/objects").resolve()
        ):
            raise RuntimeError(
                "External object storage requires an independent, verified object backup policy; local snapshot cannot claim to cover it"
            )
        # Cleanup modules take the same OS lock. Acquisition can continue appending.
        with (root / "runtime/backup.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            command([pg / "pg_dump", "-Fc", "-f", folder / "catalog.dump"], env=env)
            check_preparation()
            command(
                [
                    pg / "pg_basebackup",
                    "-D",
                    folder / "postgres",
                    "-Fp",
                    "-X",
                    "stream",
                    "--checkpoint=spread",
                    "--max-rate=16M",
                ],
                env=env,
            )
            command([pg / "pg_verifybackup", folder / "postgres"])
            check_preparation()
            for name in ["capture.sqlite3", "archive.sqlite3"]:
                if name == "archive.sqlite3" and not (root / "runtime" / name).exists():
                    continue
                with (
                    sqlite3.connect(root / "runtime" / name, timeout=5) as src,
                    sqlite3.connect(folder / name) as dst,
                ):
                    src.backup(dst, pages=256, sleep=0.1, progress=lambda *_: check_preparation())
                    assert dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            with sqlite3.connect(folder / "capture.sqlite3") as capture:
                offsets = dict(
                    capture.execute("SELECT path,size FROM archive_offsets").fetchall()
                )
            manifest = {
                "schema": 1,
                "created_at": time.time(),
                "source_root": str(root),
                "files": [],
                "code_revision": subprocess.check_output(
                    ["git", "-C", str(root / "app"), "rev-parse", "HEAD"], text=True
                ).strip(),
            }
            policy_path = root / "runtime/storage-policy.json"
            policy = (
                json.loads(policy_path.read_text()).get("policy", {})
                if policy_path.exists()
                else {}
            )
            manifest["external_archive"] = {
                "enabled": bool(policy.get("external_enabled")),
                "included": False,
                "scope": "removable-history-tier-not-an-independent-backup",
            }
            # Explicit allowlist excludes keys unrelated to SeismicX and all caches.
            config = folder / "config"
            config.mkdir(mode=0o700)
            shutil.copy2(root / "app/.env", config / "application.env")
            if policy_path.exists():
                shutil.copy2(policy_path, config / "storage-policy.json")
            for source, name in [
                (root / "config", "deployment"),
                (root / "infra/config", "infrastructure"),
            ]:
                shutil.copytree(
                    source, config / name, ignore=shutil.ignore_patterns("*.log")
                )
            for name in ["postgresql.conf", "pg_hba.conf", "pg_ident.conf"]:
                shutil.copy2(root / "infra/postgres" / name, config / name)
            command(
                [
                    "git",
                    "-C",
                    root / "app",
                    "archive",
                    "--format=tar",
                    "-o",
                    folder / "source.tar",
                    "HEAD",
                ]
            )
            for base in ["waveforms", "runs", "edge-runs", "objects"]:
                source = root / "runtime" / base
                if not source.exists():
                    continue
                for path in source.rglob("*"):
                    check_preparation()
                    if not path.is_file() or path.is_symlink():
                        continue
                    relative = path.relative_to(root / "runtime")
                    target = folder / "runtime" / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if ".mseed" in path.name or base == "objects":
                        os.link(path, target)
                    else:
                        shutil.copy2(path, target)
                    manifest["files"].append(
                        {
                            "path": str(relative),
                            "size": offsets.get(str(path), path.stat().st_size),
                        }
                    )
            import psycopg

            target = "seismicx-" + folder.name
            with psycopg.connect(
                host=str(socket),
                port=55432,
                user="seismicx_admin",
                dbname="seismicx",
                autocommit=True,
            ) as pgdb:
                pgdb.execute(
                    "INSERT INTO state VALUES ('restore:probe',%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (json.dumps({"marker": "before", "snapshot": folder.name}),),
                )
                pgdb.execute("SELECT pg_create_restore_point(%s)", (target,))
                pgdb.execute(
                    "UPDATE state SET value=%s WHERE key='restore:probe'",
                    (json.dumps({"marker": "after", "snapshot": folder.name}),),
                )
                wal = pgdb.execute(
                    "SELECT pg_walfile_name(pg_current_wal_lsn())"
                ).fetchone()[0]
                pgdb.execute("SELECT pg_switch_wal()")
            wal_deadline = time.monotonic() + 90
            while not (root / "infra/wal" / wal).exists():
                check_preparation()
                if time.monotonic() > wal_deadline:
                    raise RuntimeError("WAL archive did not complete")
                time.sleep(1)
            manifest.update(recovery_target=target, wal_required=wal)
            # Preserve the base backup's starting WAL and all subsequent segments until offsite confirmation.
            with (folder / "manifest.json").open("w") as f:
                json.dump(manifest, f, ensure_ascii=False)
            (folder / "manifest.json").chmod(0o600)
            for path in config.rglob("*"):
                if path.is_file():
                    path.chmod(0o600)
        status(root, "backup-status.json", True, snapshot=folder.name)
        return folder
    except Exception as exc:
        status(root, "backup-status.json", False, error=type(exc).__name__)
        shutil.rmtree(folder, ignore_errors=True)
        raise


def receive(root, snapshot):
    # Called only after restic backup + repository check succeeded on the independent Mac.
    if not snapshot or Path(snapshot).name != snapshot:
        raise ValueError("Invalid snapshot")
    source = root / "infra/snapshots" / snapshot
    if not (source / "manifest.json").is_file():
        raise ValueError("Unknown snapshot")
    status(root, "offsite-status.json", True, snapshot=snapshot)
    # Keep the newest prepared snapshot for incremental transfers and drill reproducibility.
    for path in (root / "infra/snapshots").iterdir():
        if path.is_dir() and path.name < snapshot:
            shutil.rmtree(path)
    # Retain WAL from oldest remaining base backup start. Never delete based only on mtime.
    labels = []
    import re

    for path in (root / "infra/snapshots").glob("*/postgres/backup_label"):
        found = re.search(r"\(file ([A-F0-9]{24})\)", path.read_text())
        if found:
            labels.append(found[1])
    if labels:
        cutoff = min(labels)
        for path in (root / "infra/wal").iterdir():
            if (
                re.fullmatch(r"[A-F0-9]{24}", path.name)
                and path.name[:8] == cutoff[:8]
                and path.name < cutoff
            ):
                path.unlink()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("action", choices=["prepare", "receipt"])
    parser.add_argument("--snapshot")
    args = parser.parse_args()
    if args.action == "prepare":
        print(prepare(args.root.resolve()).name)
    else:
        receive(args.root.resolve(), args.snapshot)
