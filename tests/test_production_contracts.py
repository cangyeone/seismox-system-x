import json
import sqlite3
import subprocess
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend.liveness import expired
from backend.http.trace import RequestTrace
from backend.telemetry import EventJournal
from deploy.macos.release import Deployment, SERVICES, compatible, schema_signature


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        "bad",
        {},
        {"pid": 8},
        {"pid": 8, "monotonic": 1, "ttl": float("inf")},
        {"pid": 8, "monotonic": float("nan"), "ttl": 30},
    ],
)
def test_invalid_heartbeat_is_expired(value):
    assert expired(value, 8, clock=2)


def test_request_trace_redacts_and_survives_application_exception(monkeypatch):
    entries = []

    class Journal:
        emit = staticmethod(entries.append)

    monkeypatch.setattr("backend.http.trace.journal", lambda _: Journal())
    app = FastAPI()
    app.add_middleware(RequestTrace, module="review")

    @app.get("/api/events/{eid}")
    def broken(eid):
        raise RuntimeError("SECRET_DATABASE_PATH")

    with TestClient(app) as client:
        response = client.get(
            "/api/events/SECRET_EVENT?token=SECRET_QUERY",
            headers={"Authorization": "SECRET_AUTH", "X-Request-ID": "SECRET_ID"},
        )
        assert response.status_code == 500
        assert len(response.headers["x-request-id"]) == 32
        assert "SECRET" not in response.text
        assert "SECRET" not in json.dumps(entries)
        assert entries[-1]["route"] == "/api/events/{eid}"
        assert entries[-1]["outcome"] == "RuntimeError"
        assert entries[-1]["request_id"] == response.headers["x-request-id"]
        rid = "a" * 32
        assert (
            client.get("/not-found", headers={"X-Request-ID": rid}).headers[
                "x-request-id"
            ]
            == rid
        )


def test_full_telemetry_queue_does_not_block_request_path(tmp_path, monkeypatch):
    waiting = threading.Event()
    monkeypatch.setattr(EventJournal, "_write", lambda _: waiting.wait(3))
    sink = EventJournal(tmp_path, "full", capacity=1)
    try:
        started = time.monotonic()
        for _ in range(10000):
            sink.emit({"event": "test"})
        assert sink.dropped == 9999
        assert time.monotonic() - started < 1
    finally:
        waiting.set()
        sink.close()


def test_rotating_diagnostics_private_and_bounded(tmp_path):
    sink = EventJournal(tmp_path, "api", capacity=200, max_bytes=1024)
    for _ in range(100):
        sink.emit({"event": "request", "request_id": "a" * 32})
    sink.queue.join()
    sink.close()
    files = list(tmp_path.iterdir())
    assert 1 < len(files) <= 4
    assert all(
        p.stat().st_size < 1300 and p.stat().st_mode & 0o777 == 0o600 for p in files
    )
    assert all(
        json.loads(line)["event"] == "request"
        for p in files
        for line in p.read_text().splitlines()
    )


def test_unwritable_diagnostic_destination_drops_without_stalling(tmp_path):
    blocked = tmp_path / "file-not-directory"
    blocked.write_text("fixture")
    sink = EventJournal(blocked, "api")
    sink.emit({"event": "request"})
    sink.queue.join()
    assert sink.dropped == 1 and sink.thread.is_alive()
    sink.close()


def test_guardian_recovers_only_frozen_watchdog_and_respects_bootout(
    tmp_path, monkeypatch
):
    import backend.guardian as guardian

    stamp, pid = [10.0], [321]
    calls = []

    class Journal:
        emit = staticmethod(calls.append)

    monkeypatch.setattr(guardian.time, "monotonic", lambda: stamp[0])
    monkeypatch.setattr(guardian, "launchd_pid", lambda _: pid[0])
    monkeypatch.setattr(guardian, "healthy", lambda *args: False)
    monkeypatch.setattr(guardian, "beat", lambda *args, **kwargs: None)
    monkeypatch.setattr(guardian, "journal", lambda _: Journal())
    monkeypatch.setattr(
        guardian.subprocess,
        "run",
        lambda args, **kw: subprocess.CompletedProcess(args, 0),
    )
    config = {"data_dir": str(tmp_path), "watchdog": {"label": "test-watchdog"}}
    assert not guardian.check(config)["restarted"]
    stamp[0] = 25
    assert not guardian.check(config)["restarted"]
    stamp[0] = 41
    assert guardian.check(config)["restarted"]
    assert calls[-1]["module"] == "watchdog"
    pid[0] = None
    stamp[0] = 100
    assert not guardian.check(config)["restarted"]
    assert len(calls) == 1
    (tmp_path / "guardian-state.json").write_text('{"policy": {"watchdog": null}}')
    assert not guardian.check(config)["restarted"]


def test_contract_covers_all_operations_and_security():
    from backend.http.docs import contract, schema
    from scripts.export_api import artifacts
    from backend.http.policy import access_for

    output = contract()
    assert output["paths"].keys() == schema()["paths"].keys()
    assert sum(len(ops) for ops in output["paths"].values()) == 55
    for path, operations in output["paths"].items():
        for method, op in operations.items():
            assert op["x-access"] == access_for(path, method)
            assert op["description"] and op["x-module"]
    assert output["paths"]["/api/settings"]["put"]["security"] == [
        {"AdminSession": [], "CSRF": []}
    ]
    assert output["paths"]["/api/internal/llm"]["post"]["security"] == [
        {"ModelRelay": []}
    ]
    assert output["paths"]["/api/auth/users"]["post"]["x-access"] == "owner"
    assert output["paths"]["/api/auth/users"]["post"]["security"] == [
        {"AdminSession": [], "CSRF": []}
    ]
    assert output["paths"]["/api/auth/setup"]["post"]["security"] == []
    for path, content in artifacts().items():
        assert path.read_text() == content


def test_release_contract_rejects_incompatible_changes():
    current = {
        "api_contract": 1,
        "database_generation": 1,
        "python": "3.12",
        "upgrade_policy": "same-schema-and-dependencies",
    }
    compatible(current, {**current, "version": "2.3.0"})
    for key in ("api_contract", "database_generation", "python", "upgrade_policy"):
        with pytest.raises(ValueError):
            compatible(current, {**current, key: "changed"})


def test_release_waits_for_asynchronous_launchd_removal(tmp_path, monkeypatch):
    import deploy.macos.release as release

    statuses = iter([0, 0, 0, 113])  # bootout acknowledgement, still exiting, absent
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, next(statuses))

    monkeypatch.setattr(release.subprocess, "run", run)
    monkeypatch.setattr(release.time, "sleep", lambda _: None)
    Deployment(tmp_path).stop("analysis")
    assert len(calls) == 4
    assert calls[0][1] == "bootout"
    assert all(call[1] == "print" for call in calls[1:])


def test_rollback_restores_source_and_services_without_erasing_new_data(
    tmp_path, monkeypatch
):
    root = tmp_path
    app = root / "app"
    for name in ("app", "runtime", "config", "agents", "backups/test/agents"):
        (root / name).mkdir(parents=True, exist_ok=True)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=app, text=True).strip()

    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    (app / "source.txt").write_text("old")
    git("add", ".")
    git("commit", "-qm", "old")
    old = git("rev-parse", "HEAD")
    (app / "source.txt").write_text("new")
    git("commit", "-qam", "new")
    new = git("rev-parse", "HEAD")
    database = root / "runtime/seismicx.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE events(id TEXT)")
        db.execute("INSERT INTO events VALUES ('received-after-release')")
    backup = root / "backups/test"
    (backup / "watchdog.json").write_text('{"services":{}}')
    (backup / "agents/org.seismicx.api.plist").write_text("old-agent")
    (root / "agents/org.seismicx.guardian.plist").write_text("new-agent")
    deploy = Deployment(root)
    deploy.agents = root / "agents"
    calls = []
    original = deploy.run
    monkeypatch.setattr(deploy, "stop", lambda name: calls.append(("stop", name)))
    monkeypatch.setattr(deploy, "readiness", lambda _: calls.append(("ready",)))
    monkeypatch.setattr(
        deploy,
        "run",
        lambda *args, **kw: calls.append(args)
        if args[0] == "launchctl" or str(args[0]) == str(deploy.python)
        else original(*args, **kw),
    )
    record = {
        "previous": old,
        "target": new,
        "schema": schema_signature(database),
        "status": "switching",
    }
    deploy.restore(backup, record)
    assert git("rev-parse", "HEAD") == old
    assert (app / "source.txt").read_text() == "old"
    assert (root / "agents/org.seismicx.api.plist").read_text() == "old-agent"
    assert not (root / "agents/org.seismicx.guardian.plist").exists()
    with sqlite3.connect(database) as db:
        assert (
            db.execute("SELECT id FROM events").fetchone()[0]
            == "received-after-release"
        )
    assert record["status"] == "rolled_back"
    assert len([c for c in calls if c[0] == "stop"]) == len(SERVICES)
    # Inject failed readiness into a real Git/SQLite release transaction: the
    # automatic exception path must invoke rollback and retain live records.
    (app / ".env").write_text("# private test configuration\n")
    (root / "config/watchdog.json").write_text('{"services": {}}')
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE jobs(id TEXT, status TEXT)")
    readiness_calls = []

    def fail_first(config):
        readiness_calls.append(config)
        if len(readiness_calls) == 1:
            raise RuntimeError("injected readiness failure")

    monkeypatch.setattr(deploy, "readiness", fail_first)
    record = {
        "previous": old,
        "target": new,
        "schema": schema_signature(database),
        "status": "prepared",
        "frontend": False,
    }
    with pytest.raises(RuntimeError, match="injected readiness failure"):
        deploy.apply(root, record)
    assert len(readiness_calls) == 2 and git("rev-parse", "HEAD") == old
    assert record["status"] == "rolled_back"
    with sqlite3.connect(database) as db:
        assert (
            db.execute("SELECT id FROM events").fetchone()[0]
            == "received-after-release"
        )
    # A later schema change must block rollback before stopping any live process.
    with sqlite3.connect(database) as db:
        db.execute("ALTER TABLE events ADD COLUMN changed TEXT")
    calls.clear()
    with pytest.raises(RuntimeError, match="schema changed"):
        deploy.restore(backup, record)
    assert not calls
