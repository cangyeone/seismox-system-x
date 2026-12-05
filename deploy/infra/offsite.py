"""Local-Mac pull backup: SSH read, restic encryption, verified receipt to Mac mini.

Standalone standard-library runner; install into the private backup directory so
macOS LaunchAgents don't need access to the Documents source checkout.
"""

import argparse
import hashlib
import fcntl
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone

if __package__:
    from .backup_window import BackupDeferred, full_window, guarded_run
else:
    from backup_window import BackupDeferred, full_window, guarded_run


def run(args, *, timeout=7200, **kw):
    return subprocess.run([str(a) for a in args], check=True, timeout=timeout, **kw)


def write_status(root, value):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=root, prefix=".status-", delete=False
        ) as handle:
            temporary = Path(handle.name)
            json.dump(value, handle)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(root / "status.json")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def record_failure(root):
    try:
        yield
    except BlockingIOError:
        # Another backup owns the lock; do not overwrite its status.
        raise
    except BackupDeferred as exc:
        try:
            previous = json.loads((root / "status.json").read_text())
        except (OSError, ValueError):
            previous = {}
        write_status(
            root,
            {
                **previous,
                "checked_at": time.time(),
                "deferred": str(exc),
                "state": "deferred",
            },
        )
    except Exception as exc:
        try:
            previous = json.loads((root / "status.json").read_text())
        except (OSError, ValueError):
            previous = {}
        write_status(
            root,
            {
                **previous,
                "ok": False,
                "checked_at": time.time(),
                "error": type(exc).__name__,
            },
        )
        raise


def synchronize(root, host="mini", remote="/Users/yuziye/SeismicX"):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "backup.lock").open("a") as lock, record_failure(root):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ssh = ["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host]
        remote_path = shlex.quote(remote)
        remote_program = (
            f"/usr/sbin/taskpolicy -b {remote_path}/venv/bin/python "
            f"{remote_path}/app/deploy/infra/backup.py --root {remote_path}"
        )

        def remote_backup(action, *, timeout=10):
            result = subprocess.run(
                [*ssh, f"{remote_program} {action}"],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if result.returncode == 75:
                raise BackupDeferred(result.stdout.strip() or "source_busy")
            result.check_returncode()
            return result.stdout.strip()

        def check_source():
            try:
                remote_backup("probe")
            except subprocess.SubprocessError as error:
                raise BackupDeferred("source_health_check_failed") from error

        remote_backup("enabled")
        key = root / "restic-password"
        if not key.exists():
            fd = os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_urlsafe(48))
        restic = str(root / "bin/restic")
        env = {
            **os.environ,
            "RESTIC_REPOSITORY": str(root / "repository"),
            "RESTIC_PASSWORD_FILE": str(key),
        }
        if not (root / "repository/config").exists():
            run([restic, "init"], env=env)
        stage = root / "staging"
        stage.mkdir(mode=0o700, exist_ok=True)
        checkpoint = root / "full-status.json"
        prior = json.loads(checkpoint.read_text()) if checkpoint.exists() else {}
        existing = prior.get("snapshot")
        if full_window(minimum_minutes=15):
            snapshots = json.loads(remote_backup("inventory"))
            latest = snapshots[-1] if snapshots else None
            prepared = (
                datetime.strptime(latest, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
                if latest
                else None
            )
            if not prepared or time.time() - prepared.timestamp() >= 86400:
                latest = remote_backup("prepare", timeout=95 * 60)
            existing = latest
        if not existing or Path(existing).name != existing:
            raise BackupDeferred("waiting_for_verified_full_backup")
        full = existing != prior.get("snapshot")
        transfers = [(f"{remote}/infra/wal/", stage / "wal")]
        if full:
            transfers.insert(
                0, (f"{remote}/infra/snapshots/{existing}/", stage / "snapshot")
            )
        # Keep only the private WAL transfer cache between runs; waveform/config staging
        # is removed after encryption. A daily base snapshot is never re-pulled every 15m.
        for source, target in transfers:
            target.mkdir(exist_ok=True)

            def check_transfer():
                if full and not full_window():
                    raise BackupDeferred("full_backup_window_ended")
                check_source()

            guarded_run(
                [
                    "/usr/bin/rsync",
                    "-a",
                    "--delete",
                    "--partial-dir=.rsync-partial",
                    "--bwlimit=4096",
                    "--timeout=120",
                    "-e",
                    "ssh -o BatchMode=yes -o ConnectTimeout=10",
                    host + ":" + source,
                    target,
                ],
                check_transfer,
                timeout=5400,
                interval=10,
            )
        if full:
            manifest_path = stage / "snapshot/manifest.json"
            manifest = json.loads(manifest_path.read_text())
            for record in manifest["files"]:
                path = (stage / "snapshot/runtime" / record["path"]).resolve()
                if not path.is_relative_to((stage / "snapshot/runtime").resolve()):
                    raise ValueError("Invalid evidence path")
                if path.stat().st_size < record["size"]:
                    raise RuntimeError("Backup waveform was truncated")
                with path.open("r+b") as f:
                    f.truncate(record["size"])
                h = hashlib.sha256()
                with path.open("rb") as f:
                    for block in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(block)
                record["sha256"] = h.hexdigest()
            manifest_path.write_text(json.dumps(manifest))
            if not (stage / "wal" / manifest["wal_required"]).is_file():
                raise RuntimeError("Backup recovery WAL is missing")
        remote_backup("enabled")
        run(
            [
                restic,
                "backup",
                "--tag",
                "seismicx",
                "--tag",
                "full" if full else "wal",
                "--tag",
                existing,
                "--exclude",
                ".rsync-partial",
                stage if full else stage / "wal",
            ],
            env=env,
        )
        if full:
            run([restic, "check"], env=env)
            remote_backup(f"receipt --snapshot {shlex.quote(existing)}", timeout=300)
            checkpoint.write_text(
                json.dumps({"snapshot": existing, "verified_at": time.time()})
            )
            checkpoint.chmod(0o600)
        # Pruning and restore drills run only after verifying a new full backup.
        if full:
            run(
                [
                    restic,
                    "forget",
                    "--tag",
                    "seismicx",
                    # Snapshot-ID tags are provenance, not retention groups. Grouping
                    # by tags would keep every dated snapshot forever. The source
                    # paths keep full backups and WAL-only backups in separate groups.
                    "--group-by",
                    "host,paths",
                    "--keep-within-hourly",
                    "24h",
                    "--keep-daily",
                    "2",
                    "--prune",
                ],
                env=env,
            )
        last_drill = root / "restore-status.json"
        previous = json.loads(last_drill.read_text()) if last_drill.exists() else {}
        if full and time.time() - previous.get("last_success", 0) > 7 * 86400:
            from restore_drill import verify_files, restore

            restored = root / "restore-export"
            if restored.exists():
                shutil.rmtree(restored)
            run(
                [
                    restic,
                    "restore",
                    "latest",
                    "--tag",
                    "full",
                    "--target",
                    restored,
                ],
                env=env,
            )
            restored_snapshot = next(
                p
                for p in restored.rglob("manifest.json")
                if (p.parent / "catalog.dump").exists()
            ).parent
            result = verify_files(restored_snapshot)
            work = root / ("restore-cluster-" + str(int(time.time())))
            result.update(
                restore(restored_snapshot, restored_snapshot.parent / "wal", work)
            )
            result.update(ok=True, last_success=time.time())
            last_drill.write_text(json.dumps(result))
            last_drill.chmod(0o600)
            code = (
                "import sys,pathlib; p=pathlib.Path("
                + repr(remote + "/runtime/restore-status.json")
                + "); p.write_text(sys.stdin.read()); p.chmod(0o600)"
            )
            run(
                [*ssh, remote_path + "/venv/bin/python -c " + shlex.quote(code)],
                input=json.dumps(result),
                text=True,
            )
            shutil.rmtree(restored)
            shutil.rmtree(work)
        if full and (stage / "snapshot").exists():
            shutil.rmtree(stage / "snapshot")
        value = {
            "ok": True,
            "checked_at": time.time(),
            "last_success": time.time(),
            "snapshot": existing,
            "repository": str(root / "repository"),
            "full_backup": full,
        }
        write_status(root, value)
        return value


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--host", default="mini")
    parser.add_argument("--remote", default="/Users/yuziye/SeismicX")
    a = parser.parse_args()
    print(json.dumps(synchronize(a.root, a.host, a.remote)))
