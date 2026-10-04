"""One-way v2 -> PostgreSQL cutover after rehearsal, with a stopped-writer snapshot.

If import fails, source and credentials are restored before restarting v2. Once new
services start, keep PostgreSQL authoritative: never overwrite new edits with old SQLite.
"""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from deploy.macos.release import Deployment, release_lock, atomic_json
from scripts.backup import backup as snapshot

OLD = [
    "guardian",
    "watchdog",
    "display",
    "review",
    "edge",
    "worker",
    "feeds",
    "briefs",
    "analysis",
    "waveforms",
    "api",
    "collector",
    "storage",
]


def apply(root, revision, expect):
    deployment = Deployment(root)
    if deployment.git("rev-parse", "HEAD") != expect or deployment.git(
        "status", "--porcelain"
    ):
        raise RuntimeError("Unexpected or dirty deployed source")
    target = deployment.git("rev-parse", revision + "^{commit}")
    deployment.run("git", "merge-base", "--is-ancestor", expect, target)
    config = root / "infra/config/application.env"
    if not config.exists():
        raise RuntimeError("Install infrastructure and complete rehearsal first")
    if not (root / "infra/rehearsal.json").exists():
        raise RuntimeError("Rehearsal evidence required")
    evidence = json.loads((root / "infra/rehearsal.json").read_text())
    expected_schema = hashlib.sha256(
        deployment.git("show", target + ":backend/schema.sql").encode()
    ).hexdigest()
    if not evidence.get("ok") or evidence.get("schema_sha256") != expected_schema:
        raise RuntimeError("Rehearsal does not match the target schema")
    backup = (
        root
        / "backups"
        / ("postgres-cutover-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
    )
    backup.mkdir(mode=0o700)
    shutil.copy2(root / "app/.env", backup / "application.env")
    shutil.copytree(root / "app/dist", backup / "dist")
    record = {
        "previous": expect,
        "target": target,
        "status": "stopping",
        "authoritative": "sqlite",
    }
    atomic_json(backup / "cutover.json", record)
    started_new = False
    with release_lock(root):
        try:
            # Stop public gateway first, then drain in-flight scientific work before stopping workers.
            for name in OLD[:5]:
                deployment.stop(name)
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                with sqlite3.connect(
                    root / "runtime/seismicx.sqlite3", timeout=2
                ) as db:
                    if not db.execute(
                        "SELECT 1 FROM jobs WHERE status='running' LIMIT 1"
                    ).fetchone():
                        break
                time.sleep(1)
            else:
                raise RuntimeError("Scientific job did not drain; refusing cutover")
            for name in OLD[5:]:
                deployment.stop(name)
            saved = snapshot(root / "runtime/seismicx.sqlite3", backup / "database")
            record["sqlite_backup"] = saved
            deployment.run("git", "merge", "--ff-only", target)
            content = (
                (backup / "application.env").read_text().rstrip()
                + "\n"
                + config.read_text()
            )
            (root / "app/.env").write_text(content)
            (root / "app/.env").chmod(0o600)
            deployment.run(
                deployment.python,
                root / "app/deploy/infra/migrate.py",
                backup / "database/seismicx.sqlite3",
                "--capture",
                "--report",
                backup / "migration.json",
                timeout=600,
            )
            record.update(status="starting", authoritative="postgresql")
            atomic_json(backup / "cutover.json", record)
            # Caller staged a frontend from this exact target; backend/data verified before opening traffic.
            staged = root / "infra/staged-dist"
            if not (staged / "index.html").exists():
                raise RuntimeError("Verified frontend missing")
            shutil.rmtree(root / "app/dist")
            shutil.copytree(staged, root / "app/dist")
            started_new = True
            deployment.run(
                deployment.python,
                root / "app/deploy/macos/install_launch_agents.py",
                "--root",
                root,
                "--services",
                "storage",
                "collector",
                "bus-publish",
                "bus-waveforms",
                "bus-association",
                "bus-catalog",
                "metrics",
                "worker",
                "edge",
                "feeds",
                "briefs",
                "api",
                "review",
                "waveforms",
                "analysis",
                "display",
                "watchdog",
                timeout=180,
            )
            deployment.readiness(
                json.loads((root / "config/watchdog.json").read_text()), timeout=180
            )
            (root / "runtime/deployed-revision").write_text(target + "\n")
            record["status"] = "ready"
            atomic_json(backup / "cutover.json", record)
            print(json.dumps({"ok": True, "backup": str(backup), "revision": target}))
        except Exception:
            if not started_new:
                deployment.run("git", "switch", "--detach", expect)
                shutil.copy2(backup / "application.env", root / "app/.env")
                shutil.rmtree(root / "app/dist")
                shutil.copytree(backup / "dist", root / "app/dist")
                deployment.run(
                    deployment.python,
                    root / "app/deploy/macos/install_launch_agents.py",
                    "--root",
                    root,
                    "--services",
                    *reversed(OLD),
                )
                record["status"] = "rolled_back_before_opening"
                record["authoritative"] = "sqlite"
            else:
                record["status"] = "needs_forward_repair"
            atomic_json(backup / "cutover.json", record)
            raise


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--revision", required=True)
    p.add_argument("--expect", required=True)
    p.add_argument("--apply", action="store_true")
    a = p.parse_args()
    if not a.apply:
        raise SystemExit("This command requires --apply after rehearsal")
    apply(a.root.resolve(), a.revision, a.expect)
