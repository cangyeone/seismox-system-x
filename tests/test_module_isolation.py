"""Failure injection at process/HTTP/queue boundaries, without live providers."""

import asyncio
import multiprocessing
import os
import signal
import time
from argparse import Namespace

import httpx
import pytest
from fastapi.testclient import TestClient
from backend.config import settings
from backend.db import init_db, rows
from backend.task_queue import DurableQueue, recover


@pytest.fixture
def database(tmp_path, monkeypatch):
    for name, value in settings.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "auto_sync", False)
    init_db()
    return tmp_path


def fake_shard(args):
    # Real child process, shared only through the same atomic lease contract.
    from pathlib import Path
    from backend.liveness import beat

    settings.data_dir = Path(args.data_dir)
    while True:
        beat(f"collector-shard-{args.shard}", ttl=0.4)
        time.sleep(0.05)


def wait_until(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    pytest.fail("process did not reach expected state")


def test_shard_exit_and_hang_restart_only_failed_process(database, monkeypatch):
    from backend.collector_shards import ShardSupervisor

    monkeypatch.setattr(settings, "collector_shard_timeout_seconds", 3)
    supervisor = ShardSupervisor(
        Namespace(shards=2, data_dir=str(database)),
        target=fake_shard,
        context=multiprocessing.get_context("spawn"),
        data_dir=database,
    )
    try:
        initial = supervisor.tick()
        original = [s["pid"] for s in initial]
        wait_until(
            lambda: all(
                (database / "heartbeats" / f"collector-shard-{i}.json").exists()
                for i in range(2)
            )
        )
        os.kill(original[0], signal.SIGKILL)

        def first_recovered():
            current = supervisor.tick()
            assert current[1]["pid"] == original[1]
            return current[0]["pid"] not in {None, original[0]}

        wait_until(first_recovered)
        replacement = supervisor.entries[0]["process"].pid
        os.kill(original[1], signal.SIGSTOP)

        def second_recovered():
            current = supervisor.tick()
            assert current[0]["pid"] == replacement
            return current[1]["pid"] not in {None, original[1]}

        wait_until(second_recovered)
        assert supervisor.entries[0]["reason"] == "process_exit"
        assert supervisor.entries[1]["reason"] == "lost_progress"
    finally:
        supervisor.close()


def test_recovery_never_steals_another_module_claim(database):
    async def exercise():
        queues = [DurableQueue(lane, 3) for lane in ("briefs", "waves", "reports")]
        for q in queues:
            q.put_nowait((q.lane + ":one", {}))
            await q.get()
        recover(("waves",))
        tasks = {r["lane"]: r for r in rows("SELECT * FROM presentation_tasks")}
        assert tasks["waves"]["status"] == "queued"
        for lane in ("briefs", "reports"):
            assert tasks[lane]["status"] == "running" and tasks[lane]["token"]

    asyncio.run(exercise())


def test_hung_recovery_policy_has_grace_backoff_and_respects_stop():
    from backend.watchdog import RecoveryPolicy

    policy = RecoveryPolicy(grace=5, threshold=3)
    assert not policy.update("analysis", 10, False, 0)
    assert not policy.update("analysis", 10, False, 1)
    assert not policy.update("analysis", 10, False, 2)
    assert policy.update("analysis", 10, False, 5)
    assert not policy.update("analysis", 11, False, 6)
    assert not policy.update("analysis", None, False, 20)
    assert "analysis" not in policy.records


def test_router_has_one_owner_per_http_operation(database):
    from backend.app import app
    from backend.api_roles import create_app
    from backend.routing import ROLES, service_for

    apps = {role: create_app(role) for role in ROLES}
    contracts = {role: instance.openapi()["paths"] for role, instance in apps.items()}
    checked = 0
    for path, operations in app.openapi()["paths"].items():
        if not path.startswith("/api/"):
            continue
        for method in operations:
            owners = [
                role
                for role, contract in contracts.items()
                if method in contract.get(path, {})
            ]
            assert owners == [service_for(path, method.upper())], (path, method, owners)
            checked += 1
    assert checked >= 30  # Guard against silently passing on lazy/empty route wrappers.
    assert service_for("/api/events/e/picks", "POST") == "review"
    assert service_for("/api/waveforms/IU.TEST.00", "GET") == "waveforms"
    assert service_for("/api/analysis/report", "POST") == "analysis"


def test_module_consumer_failure_is_detected_and_read_api_remains_live(database):
    from backend.api_roles import create_app

    app = create_app("analysis")
    with TestClient(app) as analysis, TestClient(create_app("api")) as catalog:
        assert analysis.get("/internal/health").status_code == 200
        analysis.portal.call(app.state.background[0].cancel)
        time.sleep(0.05)
        assert analysis.get("/internal/health").status_code == 503
        assert catalog.get("/api/events").status_code == 200
        assert catalog.get("/api/ready").status_code == 200
        assert catalog.get("/api/settings").status_code == 401


def test_gateway_isolates_failure_preserves_security_and_static_page(database):
    from backend.gateway import app

    seen = []

    async def transport(request):
        seen.append(request)
        if request.url.port == settings.service_base_port + 3:
            raise httpx.ConnectError("private infrastructure", request=request)
        return httpx.Response(
            200,
            headers=[
                ("set-cookie", "session=one; Secure; HttpOnly"),
                ("set-cookie", "other=two"),
            ],
            stream=httpx.ByteStream(b'{"ok":true}'),
        )

    with TestClient(app, base_url="https://public.example:5012") as client:
        for role in app.state.clients:
            client.portal.call(app.state.clients[role].aclose)
            app.state.clients[role] = httpx.AsyncClient(
                transport=httpx.MockTransport(transport)
            )
        failed = client.post("/api/analysis/report")
        assert failed.status_code == 503 and "private infrastructure" not in failed.text
        result = client.post(
            "/api/auth/login",
            headers={
                "origin": "https://public.example:5012",
                "x-csrf-token": "fixture",
                "cookie": "auth=fixture",
                "x-forwarded-proto": "http",
            },
            json={},
        )
        assert (
            result.status_code == 200
            and len(result.headers.get_list("set-cookie")) == 2
        )
        forwarded = seen[-1]
        assert forwarded.headers["host"] == "public.example:5012"
        assert forwarded.headers["x-forwarded-proto"] == "https"
        assert forwarded.headers["origin"] == "https://public.example:5012"
        assert forwarded.headers["cookie"] == "auth=fixture"
        assert forwarded.headers["x-csrf-token"] == "fixture"
        client.cookies.clear()
        assert client.get("/api/auth/session").status_code == 200
        assert seen[-1].headers["cookie"] == ""
        assert client.get("/").status_code == 200
        assert client.get("/api/health").json()["module"] == "display"
        assert client.get("/internal/health").status_code == 404


def test_storage_failure_pauses_without_advancing_data(database):
    from backend.storage import problem
    from backend.liveness import beat
    from backend.db import state

    assert problem()
    beat("storage")
    state("collector-storage", {"error": "disk full"})
    assert problem() == "disk full"
    state("collector-storage", {"error": None})
    assert problem() is None
    beat("storage", ttl=-1)
    assert problem()


def test_included_auth_and_map_routers_survive_process_split(database):
    from backend.api_roles import create_app
    from backend.auth import bootstrap

    bootstrap("operator", "test-fixture-password")
    with TestClient(create_app("review")) as review:
        assert review.get("/api/auth/session").json()["authenticated"] is False
        result = review.post(
            "/api/auth/login",
            json={"username": "operator", "password": "test-fixture-password"},
        )
        assert result.status_code == 200 and result.json()["authenticated"]
        assert review.get("/api/settings").status_code == 200
    with TestClient(create_app("api")) as api:
        # Invalid tile source is handled by the map router, not a missing route.
        response = api.get("/api/map/tiles/invalid/1/0/0")
        assert response.status_code in {400, 404, 422}
        assert response.json().get("detail") != "Not Found"
