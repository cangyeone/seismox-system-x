import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from backend.config import settings
from backend.db import init_db, rows, state
from backend.task_queue import DurableQueue, recover
from backend.presentation_store import cached


@pytest.fixture
def database(tmp_path, monkeypatch):
    for name, value in settings.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "auto_sync", False)
    monkeypatch.setattr(settings, "broadcast_relay_url", "")
    init_db()
    return tmp_path


def test_atomic_dedup_and_capacity_across_independent_producers(database):
    def producer(i):
        q = DurableQueue("waves", 6)
        try:
            q.put_nowait(("wave:" + str(i % 10), {"id": i}))
            return True
        except asyncio.QueueFull:
            return False

    with ThreadPoolExecutor(max_workers=12) as pool:
        result = list(pool.map(producer, range(60)))
    assert any(result) and not all(result)
    tasks = rows("SELECT * FROM presentation_tasks")
    assert len(tasks) == 6 and len({t["task_key"] for t in tasks}) == 6
    q = DurableQueue("waves", 6)
    q.put_nowait((tasks[0]["task_key"], {}))
    assert q.qsize() == 6


def test_crash_recovery_and_stale_claim_cannot_delete_new_owner(database):
    async def run():
        first = DurableQueue("waves", 6)
        first.put_nowait(("wave:one", {"id": "event"}))
        await first.get()  # A killed process leaves this claim behind.
        recover()
        second = DurableQueue("waves", 6)
        assert await second.get() == ["wave:one", {"id": "event"}]
        first.task_done()  # A stale owner's completion cannot delete the new claim.
        assert second.qsize() == 1
        second.task_done()
        assert second.qsize() == 0

    asyncio.run(run())


def test_repeated_crash_is_bounded_and_reports_failure(database):
    async def run():
        for attempt in range(3):
            q = DurableQueue("reports", 3)
            q.put_nowait(("report:one", 7, "all"))
            await q.get()
            recover()
        assert q.qsize() == 0
        assert cached("report:one")["status"] == "failed"

    asyncio.run(run())


def test_api_restarts_preserve_queue_and_do_not_start_consumers(database):
    from backend.app import app

    with TestClient(app) as c:
        assert app.state.broadcast.tasks == []
        assert app.state.catalog_reports.worker is None
        assert c.post("/api/analysis/report?days=7").json()["status"] == "queued"
    with TestClient(app) as c:
        assert c.get("/api/analysis/report?days=7").json()["status"] == "queued"
        assert c.get("/api/ready").json()["status"] == "ready"
        assert c.get("/api/admin/health").status_code == 401
        assert c.post("/api/analysis", json={"use_llm": False}).status_code == 200
    assert DurableQueue("reports", 3).qsize() == 1


def test_model_failure_is_cached_shared_and_does_not_break_wave_worker(
    database, monkeypatch
):
    import backend.catalog_reports as reports
    from backend.broadcast import BroadcastService

    async def unavailable(*args):
        raise ConnectionError("credential-bearing-provider-url")

    monkeypatch.setattr(reports, "analyze", unavailable)
    monkeypatch.setattr(
        "backend.event_waves.wave_bundle",
        lambda e: {
            "status": "ready",
            "waves": [{"id": "real-fixture"}],
            "retry_at": 9999999999,
        },
    )

    async def run():
        a, b, wave = (
            reports.CatalogReports(),
            reports.CatalogReports(),
            BroadcastService(),
        )
        a.get(7, "all", True)
        wave.waves({"id": "event"}, True)
        a.start()
        wave.start()
        await asyncio.wait_for(
            asyncio.gather(a.queue.join(), wave.wave_queue.join()), 3
        )
        assert b.get(7, "all")["status"] == "failed"
        assert "credential" not in json.dumps(b.get(7, "all"))
        assert wave.waves({"id": "event"})["status"] == "ready"
        await a.stop()
        await wave.stop()

    asyncio.run(run())


def test_cancelled_enrichment_releases_pending_report(database, monkeypatch):
    from backend.catalog_reports import CatalogReports

    entered = None

    async def run():
        nonlocal entered
        entered = asyncio.Event()

        async def slow(*args):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr("backend.catalog_reports.analyze", slow)
        report = CatalogReports()
        report.get(1, "all", True)
        report.start()
        await asyncio.wait_for(entered.wait(), 2)
        await report.stop()
        row = rows("SELECT * FROM presentation_tasks")[0]
        assert row["status"] == "queued" and row["token"] is None

    asyncio.run(run())


def test_health_reports_stale_services_but_api_ready(database, monkeypatch):
    from backend.health import snapshot, ready

    monkeypatch.setattr(settings, "edge_enabled", False)
    assert snapshot()["status"] == "degraded"
    assert ready()["status"] == "ready"
    from backend.liveness import beat

    for name in (
        "display",
        "api",
        "review",
        "waveforms",
        "analysis",
        "briefs",
        "worker",
        "magnitude",
        "quality",
        "refinement",
        "training",
        "collector",
        "feeds",
        "storage",
        "archive",
    ):
        beat(name)
    assert snapshot()["status"] == "ok"
    beat("collector", ttl=-1)
    assert snapshot()["services"]["collector"]["status"] == "stale"


def test_sqlite_backup_is_consistent_private_and_never_overwritten(database):
    from scripts.backup import backup

    state("test", {"before": True})
    destination = database / "snapshot"
    manifest = backup(database / "seismicx.sqlite3", destination)
    state("test", {"after": True})
    with sqlite3.connect(destination / "seismicx.sqlite3") as db:
        assert json.loads(
            db.execute("SELECT value FROM state WHERE key='test'").fetchone()[0]
        ) == {"before": True}
    assert manifest["scope"] == "database-only"
    assert (destination / "seismicx.sqlite3").stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        backup(database / "seismicx.sqlite3", destination)


def test_bootstrap_preserves_secrets_and_quotes_paths(tmp_path):
    from deploy.macos.bootstrap import write_environment
    from dotenv import dotenv_values

    p = tmp_path / ".env"
    root = tmp_path / "operator's Mac"
    write_environment(p, root)
    assert dotenv_values(p)["SEISMICX_DATA_DIR"] == str(root / "runtime")
    p.write_text("SEISMICX_LLM_API_KEY=keep-private\n")
    assert write_environment(p, root) is False
    assert p.read_text() == "SEISMICX_LLM_API_KEY=keep-private\n"


def test_duplicate_service_instance_cannot_take_recovery_lock(database):
    from backend.service_runtime import service_lock

    with service_lock("enrichment"):
        with pytest.raises(RuntimeError, match="已有运行实例"):
            with service_lock("enrichment"):
                pytest.fail("duplicate instance acquired the lock")
    with service_lock("enrichment"):
        pass


def test_api_readiness_reports_database_failure_without_requiring_identity(
    database, monkeypatch
):
    from backend.app import app

    with TestClient(app) as client:

        def broken():
            raise sqlite3.OperationalError("private filesystem path")

        monkeypatch.setattr("backend.health.ready", broken)
        assert client.get("/api/health").status_code == 200
        result = client.get("/api/ready")
        assert result.status_code == 503 and result.json() == {"status": "unavailable"}


def test_algorithm_installation_is_pinned_and_failed_fetch_leaves_no_target(
    tmp_path, monkeypatch
):
    import subprocess
    from scripts.install_algorithms import install

    source, target = tmp_path / "source", tmp_path / "installed"
    subprocess.run(["git", "init", "--quiet", str(source)], check=True)
    (source / "contract.txt").write_text("pinned algorithm fixture")
    subprocess.run(["git", "-C", str(source), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(source),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "fixture",
        ],
        check=True,
    )
    revision = subprocess.check_output(
        ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
    ).strip()
    install(target, repo=str(source), revision=revision)
    assert (target / "contract.txt").read_text() == "pinned algorithm fixture"
    assert install(target, repo=str(source), revision=revision) == target
    with pytest.raises(ValueError):
        install(target, repo=str(source), revision="0" * 40)
    broken = tmp_path / "not-installed"
    with pytest.raises(subprocess.CalledProcessError):
        install(broken, repo=str(tmp_path / "missing-repository"), revision=revision)
    assert not broken.exists() and not list(tmp_path.glob(".not-installed-*"))
