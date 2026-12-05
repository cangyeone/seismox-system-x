"""Architectural boundaries and adverse-load behaviour, beyond ordinary happy paths."""

import asyncio
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from backend.config import settings
from backend.db import init_db, rows
from backend.task_queue import DurableQueue


@pytest.fixture
def database(tmp_path, monkeypatch):
    for name, value in settings.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "auto_sync", False)
    init_db()
    return tmp_path


@pytest.mark.parametrize("role", ["api", "review", "waveforms", "analysis"])
def test_modules_start_and_serve_with_unrelated_dependencies_unavailable(
    tmp_path, role
):
    # A clean interpreter is essential: already-imported modules would mask coupling.
    isolated = {
        "api": [
            "backend.http.review",
            "backend.http.waveforms",
            "backend.http.analysis",
            "backend.analysis",
            "backend.catalog_reports",
            "backend.event_waves",
            "backend.broadcast_context",
            "backend.sources",
            "backend.broadcast_feeds",
        ],
        "review": [
            "backend.http.catalog",
            "backend.http.waveforms",
            "backend.http.analysis",
            "backend.event_briefs",
            "backend.event_waves",
            "backend.catalog_reports",
            "backend.map_tiles",
            "backend.sources",
        ],
        "waveforms": [
            "backend.http.catalog",
            "backend.http.review",
            "backend.http.analysis",
            "backend.event_briefs",
            "backend.analysis",
            "backend.catalog_reports",
            "backend.broadcast_context",
            "backend.map_tiles",
        ],
        "analysis": [
            "backend.http.catalog",
            "backend.http.review",
            "backend.http.waveforms",
            "backend.event_briefs",
            "backend.event_waves",
            "backend.broadcast_context",
            "backend.map_tiles",
            "backend.sources",
        ],
    }
    blocked = ["backend.app", "backend.algorithms", "torch", "mlx_lm", *isolated[role]]
    script = """
import sys, importlib.abc
blocked = BLOCKED
class BrokenDependency(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, *args):
        if any(fullname == p or fullname.startswith(p + '.') for p in blocked):
            raise ImportError('deliberately unavailable: ' + fullname)
sys.meta_path.insert(0, BrokenDependency())
from backend.api_roles import create_app
from backend.db import init_db
from backend.auth import bootstrap
from fastapi.testclient import TestClient
init_db()
bootstrap('operator', 'fixture-password')
with TestClient(create_app(ROLE)) as client:
    assert client.get('/internal/health').status_code == 200
    if ROLE == 'api':
        assert client.get('/api/events').status_code == 200
        assert client.get('/api/broadcast/feed').status_code == 200
        assert not hasattr(client.app.state, 'catalog_reports')
        assert not hasattr(client.app.state, 'waveforms')
    elif ROLE == 'review':
        r = client.post('/api/auth/login', json={'username':'operator','password':'fixture-password'})
        assert r.status_code == 200
        assert client.get('/api/settings').status_code == 200
        assert not hasattr(client.app.state, 'map_tiles')
    elif ROLE == 'waveforms':
        r = client.get('/api/waveforms/XX.MISSING.?start=2026-01-01T00:00:00Z&end=2026-01-01T00:01:00Z')
        assert r.status_code == 404
        assert not hasattr(client.app.state, 'briefs')
    else:
        assert client.post('/api/analysis', json={'use_llm':False}).status_code == 200
    assert not any(p in sys.modules for p in blocked)
""".replace("BLOCKED", repr(blocked)).replace("ROLE", repr(role))
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={
            **os.environ,
            "SEISMICX_DATA_DIR": str(tmp_path),
            "SEISMICX_AUTO_SYNC": "false",
        },
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_empty_queues_do_not_take_writer_lock_and_busy_claims_do_not_freeze_loop(
    database,
):
    async def run():
        queue = DurableQueue("waves", 6)
        # Hold SQLite's actual write lock; WAL readers should remain responsive.
        writer = sqlite3.connect(database / "seismicx.sqlite3")
        writer.execute("BEGIN IMMEDIATE")
        try:
            started = time.monotonic()
            assert queue.claim() is None
            assert time.monotonic() - started < 0.2
        finally:
            writer.rollback()
        queue.put_nowait(("wave:pending", {}))
        writer.execute("BEGIN IMMEDIATE")
        task = asyncio.create_task(queue.get())
        try:
            ticks = 0
            began = time.monotonic()
            for _ in range(12):
                await asyncio.sleep(0.02)
                ticks += 1
            assert not task.done() and ticks == 12
            assert time.monotonic() - began < 1.0
            writer.rollback()
            assert await asyncio.wait_for(task, 2) == ["wave:pending", {}]
            queue.task_done()
        finally:
            writer.rollback()
            writer.close()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_cancellation_at_claim_commit_releases_the_task(database, monkeypatch):
    queue = DurableQueue("reports", 3)
    queue.put_nowait(("report:race", 7, "all"))
    committed, finish = threading.Event(), threading.Event()
    claim = queue.claim

    def delayed_claim():
        value = claim()
        committed.set()
        assert finish.wait(3)
        return value

    monkeypatch.setattr(queue, "claim", delayed_claim)

    async def run():
        task = asyncio.create_task(queue.get())
        assert await asyncio.to_thread(committed.wait, 2)
        task.cancel()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    row = rows("SELECT * FROM presentation_tasks")[0]
    assert row["status"] == "queued" and row["token"] is None
    assert queue.current is None


def test_slow_stream_occupies_only_its_module_budget_and_cancellation_frees_slot():
    from backend.http.admission import ModuleAdmission, DEFAULT_LIMITS

    async def run():
        app = FastAPI()
        entered, release = asyncio.Event(), asyncio.Event()

        @app.get("/api/waveforms/{sid}")
        async def waves(sid):
            async def content():
                entered.set()
                yield b"first"
                await release.wait()
                yield b"last"

            return StreamingResponse(content())

        @app.get("/api/events")
        async def catalog():
            return {"items": []}

        guarded = ModuleAdmission(app, limits={**DEFAULT_LIMITS, "waveforms": 1})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=guarded), base_url="http://fixture"
        ) as client:
            slow = asyncio.create_task(client.get("/api/waveforms/XX.ONE."))
            await asyncio.wait_for(entered.wait(), 1)
            overloaded = await client.get("/api/waveforms/XX.TWO.")
            assert overloaded.status_code == 429
            assert (await client.get("/api/events")).status_code == 200
            slow.cancel()
            await asyncio.gather(slow, return_exceptions=True)
            assert guarded.active["waveforms"] == 0
            release.set()
            assert (await client.get("/api/waveforms/XX.TWO.")).status_code == 200

    asyncio.run(run())


def test_database_errors_are_retryable_and_redacted_including_identity(
    database, monkeypatch
):
    from backend.api_roles import create_app

    with TestClient(create_app("review")) as client:

        def broken(*args):
            raise sqlite3.OperationalError("private password and filesystem")

        monkeypatch.setattr("backend.auth.identity", broken)
        response = client.get("/api/settings")
        assert response.status_code == 503 and response.headers["Retry-After"] == "2"
        assert "private" not in response.text
        assert client.get("/internal/health").status_code == 200


def test_aggregate_and_independent_http_contracts_match():
    from backend.app import app
    from backend.http.docs import schema

    expected = {
        path: value
        for path, value in app.openapi()["paths"].items()
        if path.startswith("/api/")
    }
    documented = dict(schema()["paths"])
    assert documented.pop("/api/dashboard")["get"]["operationId"] == "dashboard_api_dashboard_get"
    assert documented == expected
    assert schema()["components"] == app.openapi()["components"]


def test_analysis_keeps_database_fault_distinct_from_model_failure(
    database, monkeypatch
):
    from backend.api_roles import create_app

    async def broken(*args):
        raise sqlite3.OperationalError("private SQL data")

    monkeypatch.setattr("backend.analysis.analyze", broken)
    with TestClient(create_app("analysis")) as client:
        response = client.post("/api/analysis", json={"use_llm": False})
        assert response.status_code == 503
        assert "private SQL" not in response.text


def test_stuck_claim_is_visible_to_supervision_before_a_task_is_acquired(database):
    from backend.api_roles import create_app

    app = create_app("waveforms")
    with TestClient(app) as client:
        queue = app.state.queue
        assert queue.claimed_at is None

        async def stall():
            # Keep the consumer alive, as a blocked claim thread would be.
            await asyncio.Event().wait()

        async def replace_consumer():
            old = app.state.background[0]
            old.cancel()
            await asyncio.gather(old, return_exceptions=True)
            app.state.background = [asyncio.create_task(stall())]
            queue.claim_started_at = time.monotonic() - 181

        client.portal.call(replace_consumer)
        assert client.get("/internal/health").status_code == 503
