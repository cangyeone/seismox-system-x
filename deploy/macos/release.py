"""Guarded same-schema Mac release with verified backup and source/service rollback."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

SERVICES = (
    "guardian",
    "watchdog",
    "display",
    "review",
    "worker",
    "collector",
    "edge",
    "feeds",
    "api",
    "waveforms",
    "analysis",
    "briefs",
    "storage",
)
BASELINE = "fa27a7e5b085ed4fea5f1e2d4e64b258ff948435"


def atomic_json(path, value):
    temp = path.with_suffix(".tmp")
    with temp.open("w") as handle:
        json.dump(value, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    temp.replace(path)


def schema_signature(path):
    with sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True) as db:
        rows = db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
        ).fetchall()
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def compatible(current, target):
    required = ("api_contract", "database_generation", "python", "upgrade_policy")
    if any(current.get(k) != target.get(k) for k in required):
        raise ValueError(
            "Release contract changed; use an explicitly tested migration plan"
        )
    if target.get("upgrade_policy") != "same-schema-and-dependencies":
        raise ValueError("Unsupported automatic upgrade policy")


@contextmanager
def release_lock(root):
    with (root / "config/release.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class Deployment:
    def __init__(self, root):
        self.root = root.resolve()
        self.app = self.root / "app"
        self.python = self.root / "venv/bin/python"
        self.agents = Path.home() / "Library/LaunchAgents"
        self.domain = f"gui/{os.getuid()}"

    def run(self, *args, cwd=None, **kwargs):
        return subprocess.run(
            [str(a) for a in args],
            cwd=cwd or self.app,
            check=True,
            timeout=kwargs.pop("timeout", 120),
            **kwargs,
        )

    def git(self, *args):
        return self.run("git", *args, capture_output=True, text=True).stdout.strip()

    def stop(self, name):
        label = f"{self.domain}/org.seismicx.{name}"
        # bootout may fail if absent; verify it really is absent before changing code.
        subprocess.run(["launchctl", "bootout", label], capture_output=True, timeout=40)
        # launchd can acknowledge bootout while the job is still exiting. Wait
        # for removal; an immediate print is not a reliable completion barrier.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            result = subprocess.run(
                ["launchctl", "print", label], capture_output=True, timeout=5
            )
            if result.returncode in (3, 113):
                return
            if result.returncode:
                raise RuntimeError("Cannot verify service stop: " + name)
            time.sleep(0.25)
        raise RuntimeError("Service did not stop before deadline: " + name)

    def readiness(self, config, timeout=90):
        import httpx
        from backend.watchdog import launchd_pid, healthy

        deadline = time.monotonic() + timeout
        remaining = []
        while time.monotonic() < deadline:
            remaining = [
                name
                for name, spec in config["services"].items()
                if not healthy(
                    name,
                    launchd_pid(spec["label"]),
                    self.root / "runtime",
                    spec.get("probe"),
                )
            ]
            try:
                with httpx.Client(timeout=2, trust_env=False) as client:
                    if client.get("http://127.0.0.1:5012/api/ready").status_code != 200:
                        remaining.append("database readiness")
            except httpx.HTTPError:
                remaining.append("gateway readiness")
            if not remaining:
                return
            time.sleep(1)
        raise RuntimeError("Readiness deadline: " + ", ".join(remaining))

    def restore(self, backup, record):
        if self.git("status", "--porcelain", "--untracked-files=no"):
            raise RuntimeError("Refusing rollback over local source edits")
        if self.git("rev-parse", "HEAD") not in {record["previous"], record["target"]}:
            raise RuntimeError("Current source is unrelated to this release")
        database = self.root / "runtime/seismicx.sqlite3"
        if schema_signature(database) != record["schema"]:
            raise RuntimeError(
                "Database schema changed; automatic source rollback is unsafe"
            )
        restore_services = (
            ("guardian", "watchdog", "review")
            if record["status"] == "draining"
            else SERVICES
        )
        for name in restore_services:
            self.stop(name)
        self.run("git", "switch", "--detach", record["previous"], capture_output=True)
        shutil.copy2(backup / "watchdog.json", self.root / "config/watchdog.json")
        if (backup / "dist").exists():
            shutil.rmtree(self.app / "dist")
            shutil.copytree(backup / "dist", self.app / "dist")
        for name in sorted(
            restore_services,
            key=lambda n: {"storage": -1, "watchdog": 1, "guardian": 2}.get(n, 0),
        ):
            source = backup / "agents" / f"org.seismicx.{name}.plist"
            target = self.agents / source.name
            if source.exists():
                shutil.copy2(source, target)
                self.run(
                    "launchctl",
                    "enable",
                    f"{self.domain}/org.seismicx.{name}",
                    capture_output=True,
                )
                self.run(
                    "launchctl", "bootstrap", self.domain, target, capture_output=True
                )
            elif target.exists():
                target.unlink()  # Remove only a service introduced by this release.
        self.readiness(json.loads((backup / "watchdog.json").read_text()))
        (self.root / "runtime/deployed-revision").write_text(record["previous"] + "\n")
        record["status"] = "rolled_back"
        atomic_json(backup / "deployment.json", record)

    def prepare(self, revision, expected, stage):
        if (
            __import__("dotenv")
            .dotenv_values(self.app / ".env")
            .get("SEISMICX_DATABASE_URL")
        ):
            raise ValueError(
                "PostgreSQL deployment: use deploy/infra/upgrade.py; legacy SQLite rollback is disabled"
            )
        database = self.root / "runtime/seismicx.sqlite3"
        reserve = 2 * 1024**3 + 3 * database.stat().st_size
        if (
            shutil.disk_usage(self.root).free < reserve
            or shutil.disk_usage(stage).free < reserve
        ):
            raise ValueError(
                "Insufficient free disk for staged validation and rollback backup"
            )
        if self.git("status", "--porcelain"):
            raise ValueError("Deployment checkout must be clean")
        previous = self.git("rev-parse", "HEAD")
        if previous != expected:
            raise ValueError("Installed revision differs from --expect")
        revision = self.git("rev-parse", "--verify", revision + "^{commit}")
        self.run(
            "git",
            "merge-base",
            "--is-ancestor",
            previous,
            revision,
            capture_output=True,
        )
        target = json.loads(self.git("show", revision + ":release.json"))
        current = (
            json.loads((self.app / "release.json").read_text())
            if (self.app / "release.json").exists()
            else {
                "api_contract": 1,
                "database_generation": 1,
                "python": "3.12",
                "upgrade_policy": "same-schema-and-dependencies",
            }
            if previous == BASELINE
            else {}
        )
        compatible(current, target)
        if sys.version_info[:2] != (3, 12):
            raise ValueError("Use the application's Python 3.12 environment")
        changed = set(self.git("diff", "--name-only", previous, revision).splitlines())
        if any(
            Path(p).name.startswith("requirements") and p.endswith(".txt")
            for p in changed
        ):
            raise ValueError(
                "Dependency changes require a separately validated environment; automatic upgrade refused"
            )
        # Extract trusted Git contents without touching the running checkout.
        archive = stage / "source.tar"
        with archive.open("wb") as handle:
            self.run("git", "archive", revision, stdout=handle)
        self.run("tar", "-xf", archive, "-C", stage)
        shutil.copy2(self.app / ".env", stage / ".env")
        (stage / ".env").chmod(0o600)
        from scripts.backup import backup as snapshot

        snapshot(self.root / "runtime/seismicx.sqlite3", stage / "runtime")
        signature = schema_signature(stage / "runtime/seismicx.sqlite3")
        env = {
            **os.environ,
            "SEISMICX_DATA_DIR": str(stage / "runtime"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.run(
            self.python,
            "-m",
            "compileall",
            "-q",
            "backend",
            "scripts",
            "deploy",
            cwd=stage,
            env=env,
        )
        self.run(
            self.python,
            "-c",
            "from backend.db import init_db; from backend.auth import init_auth; from backend.runtime_settings import refresh; init_db(); init_auth(); refresh()",
            cwd=stage,
            env=env,
        )
        if schema_signature(stage / "runtime/seismicx.sqlite3") != signature:
            raise ValueError(
                "Target modifies schema; requires a dedicated migration/rollback procedure"
            )
        self.run(self.python, "scripts/export_api.py", "--check", cwd=stage, env=env)
        frontend = any(
            p.startswith(("src/", "public/"))
            or p
            in {
                "package.json",
                "package-lock.json",
                "index.html",
                "vite.config.ts",
                "tsconfig.json",
            }
            for p in changed
        )
        if frontend:
            self.run("npm", "ci", cwd=stage, timeout=300)
            self.run("npm", "run", "build", cwd=stage, timeout=300)
        return {
            "previous": previous,
            "target": revision,
            "schema": signature,
            "frontend": frontend,
            "status": "prepared",
        }

    def apply(self, stage, record):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = self.root / "backups" / ("release-" + stamp)
        backup.mkdir(parents=True, mode=0o700)
        (backup / "agents").mkdir()
        for name in SERVICES:
            path = self.agents / f"org.seismicx.{name}.plist"
            if path.exists():
                shutil.copy2(path, backup / "agents")
        shutil.copy2(self.root / "config/watchdog.json", backup / "watchdog.json")
        shutil.copy2(self.app / ".env", backup / "app.env")
        (backup / "app.env").chmod(0o600)
        if record["frontend"]:
            shutil.copytree(self.app / "dist", backup / "dist")
        with (backup / "source.tar").open("wb") as handle:
            self.run("git", "archive", record["previous"], stdout=handle)
        atomic_json(backup / "deployment.json", record)
        print(json.dumps({"backup": str(backup), **record}), flush=True)
        try:
            # Stop command submission first; let any already-running science job finish.
            record["status"] = "draining"
            atomic_json(backup / "deployment.json", record)
            for name in ("guardian", "watchdog", "review"):
                self.stop(name)
            deadline = time.monotonic() + 60
            while True:
                with sqlite3.connect(
                    self.root / "runtime/seismicx.sqlite3", timeout=2
                ) as db:
                    running = db.execute(
                        "SELECT count(*) FROM jobs WHERE status='running'"
                    ).fetchone()[0]
                if not running:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        "Active scientific job did not drain; release deferred"
                    )
                time.sleep(1)
            record["status"] = "stopping"
            atomic_json(backup / "deployment.json", record)
            for name in SERVICES[2:]:
                self.stop(name)
            from scripts.backup import backup as snapshot

            snapshot(self.root / "runtime/seismicx.sqlite3", backup / "database")
            record["status"] = "switching"
            atomic_json(backup / "deployment.json", record)
            self.run("git", "merge", "--ff-only", record["target"], capture_output=True)
            if record["frontend"]:
                shutil.rmtree(self.app / "dist")
                shutil.copytree(stage / "dist", self.app / "dist")
            self.run(
                self.python,
                "deploy/macos/install_launch_agents.py",
                "--root",
                self.root,
                "--services",
                *SERVICES,
                "--dry-run",
            )
            self.run(
                self.python,
                "deploy/macos/install_launch_agents.py",
                "--root",
                self.root,
                "--services",
                *SERVICES,
                timeout=300,
            )
            self.readiness(json.loads((self.root / "config/watchdog.json").read_text()))
            (self.root / "runtime/deployed-revision").write_text(
                record["target"] + "\n"
            )
            record["status"] = "ready"
            atomic_json(backup / "deployment.json", record)
            print("Release ready: " + record["target"], flush=True)
        except BaseException:
            record["rollback_required"] = True
            atomic_json(backup / "deployment.json", record)
            self.restore(backup, record)
            print("Source/services rolled back; live data retained", flush=True)
            raise
        return backup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--revision")
    parser.add_argument("--expect")
    parser.add_argument(
        "--apply", action="store_true", help="Default only validates a staged release"
    )
    parser.add_argument(
        "--recover",
        type=Path,
        help="Roll back an interrupted/completed release using its backup",
    )
    args = parser.parse_args()
    deployment = Deployment(args.root)
    sys.path.insert(0, str(deployment.app))
    if sys.platform != "darwin":
        parser.error("This installer requires macOS launchd")
    with release_lock(deployment.root):
        if args.recover:
            folder = args.recover.resolve()
            if not folder.is_relative_to(deployment.root / "backups"):
                parser.error("Recovery folder must be under this deployment's backups")
            deployment.restore(
                folder, json.loads((folder / "deployment.json").read_text())
            )
        else:
            if not args.revision or not args.expect:
                parser.error("--revision and --expect are required")
            with tempfile.TemporaryDirectory(prefix="seismicx-release-") as directory:
                stage = Path(directory)
                record = deployment.prepare(args.revision, args.expect, stage)
                if args.apply:
                    deployment.apply(stage, record)
                else:
                    print(json.dumps(record, indent=2))


if __name__ == "__main__":
    main()
