"""PostgreSQL same-contract source upgrades: backup first, never roll back the data.

Schema/dependency changes require a dedicated reviewed migration. This command
refuses them; routine code releases use the existing PostgreSQL and capture spool.
"""

import argparse
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from deploy.macos.release import Deployment, release_lock, atomic_json
from backend.config import settings
from backend.processes import application_commands


def upgrade(root, revision, expect, apply=False, expand_schema=False):
    if not settings.database_url:
        raise ValueError("PostgreSQL deployment required")
    d = Deployment(root)
    if d.git("rev-parse", "HEAD") != expect or d.git("status", "--porcelain"):
        raise ValueError("Unexpected or dirty source")
    target = d.git("rev-parse", revision + "^{commit}")
    d.run("git", "merge-base", "--is-ancestor", expect, target)
    current = json.loads(d.git("show", expect + ":release.json"))
    future = json.loads(d.git("show", target + ":release.json"))
    for key in ["api_contract", "database_generation", "python", "upgrade_policy"]:
        if current[key] != future[key]:
            raise ValueError("Dedicated migration required: " + key)
    expansions = []
    for file in [
        "backend/schema.sql",
        "backend/capture_schema.sql",
        "requirements.txt",
        "deploy/macos/requirements-app.lock.txt",
    ]:
        old, new = (
            d.git("show", expect + ":" + file),
            d.git("show", target + ":" + file),
        )
        if old != new:
            if not expand_schema or not file.endswith("schema.sql"):
                raise ValueError("Dedicated migration required: " + file)
            from deploy.infra.schema_expansion import validate

            validate(old, new)
            expansions.append(file)
    with tempfile.TemporaryDirectory(prefix="seismicx-upgrade-", dir=root) as temporary:
        stage = Path(temporary)
        source = stage / "source.tar"
        d.run("git", "archive", "-o", source, target)
        with tarfile.open(source) as archive:
            archive.extractall(stage, filter="data")
        d.run(d.python, "-m", "compileall", "-q", stage / "backend")
        d.run("npm", "ci", cwd=stage, timeout=600, capture_output=True)
        d.run("npm", "run", "build", cwd=stage, timeout=300, capture_output=True)
        if not apply:
            return {"validated": True, "target": target, "applied": False}
        with release_lock(root):
            backup = (
                root
                / "backups"
                / ("postgres-release-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
            )
            backup.mkdir(mode=0o700)
            shutil.copy2(root / "app/.env", backup / "application.env")
            shutil.copytree(root / "app/dist", backup / "dist")
            with (
                sqlite3.connect(root / "runtime/capture.sqlite3") as source,
                sqlite3.connect(backup / "capture.sqlite3") as destination,
            ):
                source.backup(destination)
            d.run(
                "/opt/homebrew/opt/postgresql@18/bin/pg_dump",
                "-h",
                root / "infra/socket",
                "-p",
                "55432",
                "-U",
                "seismicx_admin",
                "-d",
                "seismicx",
                "-Fc",
                "-f",
                backup / "catalog.dump",
            )
            services = [
                "guardian",
                "watchdog",
                "display",
                "review",
                "edge",
                *[
                    n
                    for n in application_commands(str(d.python))
                    if n not in {"display", "review", "edge"}
                ],
            ]
            record = {
                "previous": expect,
                "target": target,
                "status": "stopping",
                "database_restored": False,
                "schema_expansions": expansions,
            }
            atomic_json(backup / "release.json", record)
            writes_opened = False

            def start():
                # Read the service graph from the selected checkout, including after
                # a source rollback. New service names must not leak into old installers.
                commands = json.loads(
                    d.run(
                        d.python,
                        "-c",
                        "import json;from backend.processes import application_commands;print(json.dumps(list(application_commands('python'))))",
                        capture_output=True,
                    ).stdout
                )
                d.run(
                    d.python,
                    root / "app/deploy/macos/install_launch_agents.py",
                    "--root",
                    root,
                    "--services",
                    *commands,
                    "watchdog",
                    timeout=180,
                )
                d.readiness(
                    json.loads((root / "config/watchdog.json").read_text()), timeout=180
                )

            try:
                ingress = {
                    "guardian",
                    "watchdog",
                    "display",
                    "review",
                    "edge",
                    "bus-association",
                    "edge-association",
                }
                for name in services:
                    if name in ingress:
                        d.stop(name)
                from backend.db import one

                deadline = time.monotonic() + 120
                while one("SELECT id FROM jobs WHERE status='running' LIMIT 1"):
                    if time.monotonic() > deadline:
                        raise RuntimeError("Scientific drain timeout")
                    time.sleep(1)
                for name in services:
                    if name not in ingress:
                        d.stop(name)
                d.run("git", "merge", "--ff-only", target)
                if expansions:
                    d.run(
                        d.python,
                        "-c",
                        "from backend.db import init_db;from backend.capture_store import init_db as capture_init;init_db();capture_init()",
                    )
                shutil.rmtree(root / "app/dist")
                shutil.copytree(stage / "dist", root / "app/dist")
                writes_opened = True
                start()
                record["status"] = "ready"
            except Exception:
                if writes_opened:
                    # New object references/envelopes can already be committed. Old
                    # source may not understand them even when DDL is additive.
                    record["status"] = "forward_repair_required"
                    atomic_json(backup / "release.json", record)
                    raise
                for name in services:
                    d.stop(name)
                d.run("git", "switch", "--detach", expect)
                shutil.rmtree(root / "app/dist")
                shutil.copytree(backup / "dist", root / "app/dist")
                start()
                record["status"] = "source_rolled_back"
                atomic_json(backup / "release.json", record)
                raise
            atomic_json(backup / "release.json", record)
            (root / "runtime/deployed-revision").write_text(target + "\n")
            return {"ok": True, "revision": target, "backup": str(backup)}


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--revision", required=True)
    p.add_argument("--expect", required=True)
    p.add_argument("--apply", action="store_true")
    p.add_argument(
        "--expand-schema",
        action="store_true",
        help="Allow validated append-only tables/indexes after rehearsal",
    )
    a = p.parse_args()
    print(
        json.dumps(
            upgrade(a.root.resolve(), a.revision, a.expect, a.apply, a.expand_schema)
        )
    )
