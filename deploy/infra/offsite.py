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


def run(args, **kw):
    return subprocess.run([str(a) for a in args], check=True, timeout=7200, **kw)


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
        ssh = ["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host]
        remote_path = shlex.quote(remote)
        # Fresh physical/complete snapshot daily; intermediate runs copy continuous WAL as well.
        query = f"{remote_path}/venv/bin/python -c \"import json,pathlib,time; p=pathlib.Path('{remote}/runtime/backup-status.json'); d=json.loads(p.read_text()) if p.exists() else {{}}; print(d.get('snapshot','') if d.get('ok') and time.time()-d.get('last_success',0)<86400 else '')\""
        existing = run([*ssh, query], capture_output=True, text=True).stdout.strip()
        if not existing:
            result = run(
                [
                    *ssh,
                    f"{remote_path}/venv/bin/python {remote_path}/app/deploy/infra/backup.py --root {remote_path} prepare",
                ],
                capture_output=True,
                text=True,
            )
            existing = result.stdout.strip().splitlines()[-1]
        if not existing or Path(existing).name != existing:
            raise ValueError("Invalid source snapshot")
        stage = root / "staging"
        stage.mkdir(mode=0o700, exist_ok=True)
        checkpoint = root / "full-status.json"
        prior = json.loads(checkpoint.read_text()) if checkpoint.exists() else {}
        full = prior.get("snapshot") != existing
        transfers = [(f"{remote}/infra/wal/", stage / "wal")]
        if full:
            transfers.insert(
                0, (f"{remote}/infra/snapshots/{existing}/", stage / "snapshot")
            )
        # Keep only the private WAL transfer cache between runs; waveform/config staging
        # is removed after encryption. A daily base snapshot is never re-pulled every 15m.
        for source, target in transfers:
            target.mkdir(exist_ok=True)
            run(
                [
                    "/usr/bin/rsync",
                    "-az",
                    "--delete",
                    "--timeout=120",
                    "-e",
                    "ssh -o BatchMode=yes -o ConnectTimeout=10",
                    host + ":" + source,
                    target,
                ]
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
                stage if full else stage / "wal",
            ],
            env=env,
        )
        run([restic, "check"], env=env)
        run(
            [
                *ssh,
                f"{remote_path}/venv/bin/python {remote_path}/app/deploy/infra/backup.py --root {remote_path} receipt --snapshot {shlex.quote(existing)}",
            ]
        )
        if full:
            checkpoint.write_text(
                json.dumps({"snapshot": existing, "verified_at": time.time()})
            )
            checkpoint.chmod(0o600)
        # Keep daily/weekly/monthly restore points. Prune only after a confirmed new snapshot.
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
                "--keep-hourly",
                "24",
                "--keep-daily",
                "7",
                "--keep-weekly",
                "4",
                "--keep-monthly",
                "3",
                "--prune",
            ],
            env=env,
        )
        last_drill = root / "restore-status.json"
        previous = json.loads(last_drill.read_text()) if last_drill.exists() else {}
        if time.time() - previous.get("last_success", 0) > 7 * 86400:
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
        if (stage / "snapshot").exists():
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
