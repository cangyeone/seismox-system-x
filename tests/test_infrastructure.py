"""Real database/broker integration. Disposable loopback clusters only."""

import asyncio
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
import uuid
import pytest
from backend.config import settings


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def postgres(tmp_path_factory):
    binary = Path("/opt/homebrew/opt/postgresql@18/bin")
    if not (binary / "initdb").exists():
        url = os.environ.get("SEISMICX_TEST_DATABASE_URL")
        if url:
            yield url
            return
        pytest.skip("Local PostgreSQL binaries or SEISMICX_TEST_DATABASE_URL required")
    folder = tmp_path_factory.mktemp("pg")
    data = folder / "data"
    p = port()
    subprocess.run(
        [
            binary / "initdb",
            "-D",
            data,
            "-U",
            "seismicx_test",
            "-A",
            "trust",
            "--no-locale",
            "--encoding=UTF8",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    process = subprocess.Popen(
        [
            binary / "postgres",
            "-D",
            data,
            "-h",
            "127.0.0.1",
            "-p",
            str(p),
            "-k",
            "/tmp",
        ],
        stdout=(folder / "postgres.log").open("w"),
        stderr=subprocess.STDOUT,
    )
    import psycopg

    url = f"postgresql://seismicx_test@127.0.0.1:{p}/postgres"
    try:
        for _ in range(100):
            try:
                with psycopg.connect(url):
                    break
            except psycopg.OperationalError:
                time.sleep(0.1)
        else:
            raise RuntimeError("Test database startup timeout")
        yield url
    finally:
        process.send_signal(__import__("signal").SIGINT)
        process.wait(15)


@pytest.fixture
def database(postgres, tmp_path, monkeypatch):
    import psycopg
    from psycopg import sql

    schema = "test_" + uuid.uuid4().hex
    with psycopg.connect(postgres, autocommit=True) as con:
        con.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    monkeypatch.setattr(
        settings, "database_url", postgres + f"?options=-csearch_path%3D{schema}"
    )
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "capture_spool", True)
    monkeypatch.setattr(settings, "nats_url", "nats://127.0.0.1:14222")
    from backend.db import init_db
    from backend.auth import init_auth
    from backend.capture_store import init_db as capture_init

    init_db()
    init_auth()
    capture_init()
    yield tmp_path
    from backend.postgres import pool

    pool().close()
    with psycopg.connect(postgres, autocommit=True) as con:
        con.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_transactional_outbox_and_duplicate_consumption(database):
    from backend.db import connect, rows
    from backend.bus import process

    with pytest.raises(RuntimeError), connect() as con:
        con.execute(
            "INSERT INTO events(id,origin_time,latitude,longitude,depth_km,source,updated_at) VALUES ('rollback','2026-01-01T00:00:00Z',0,0,1,'test','now')"
        )
        raise RuntimeError("injected before commit")
    assert not rows("SELECT * FROM outbox")
    with connect() as con:
        con.execute(
            "INSERT INTO events(id,origin_time,latitude,longitude,depth_km,source,updated_at) VALUES ('committed','2026-01-01T00:00:00Z',0,0,1,'test','now')"
        )
    message = rows("SELECT payload FROM outbox")[0]["payload"]
    process("catalog", message)
    process("catalog", message)
    assert len(rows("SELECT * FROM inbox")) == 1
    assert len(rows("SELECT * FROM events")) == 1


def test_capture_survives_postgres_failure_and_idempotent_indexing(
    database, monkeypatch
):
    from backend import capture_store as spool
    from backend.db import connect, rows
    from backend.bus import process
    from backend.edge.archive import ArchiveBatch
    import numpy as np
    from obspy import Stream, Trace, UTCDateTime

    with connect() as con:
        con.execute(
            "INSERT INTO stations(id,network,station,latitude,longitude,updated_at,enabled) VALUES ('XX.TEST.','XX','TEST',0,0,'now',1)"
        )
    spool.sync_stations()
    working = settings.database_url
    monkeypatch.setattr(
        settings, "database_url", "postgresql://unavailable@127.0.0.1:1/no_database"
    )
    trace = Trace(np.arange(100, dtype=np.int32))
    trace.stats.update(
        dict(
            network="XX",
            station="TEST",
            location="",
            channel="BHZ",
            starttime=UTCDateTime("2026-01-01"),
            sampling_rate=100,
        )
    )
    batch = ArchiveBatch("test:18000")
    batch.add(
        "XX_TEST",
        42,
        Stream([trace]),
        {"XX_TEST": [{"id": "XX.TEST.", "location": ""}]},
    )
    batch.flush()
    assert spool.state("seedlink-cursor:test:18000:XX_TEST")["sequence"] == 42
    message = spool.rows("SELECT payload FROM outbox")[0]["payload"]
    monkeypatch.setattr(settings, "database_url", working)
    process("waveforms", message)
    process("waveforms", message)
    assert len(rows("SELECT * FROM waveform_files")) == 1
    assert not spool.rows("SELECT * FROM outbox")
    assert len(rows("SELECT * FROM inbox WHERE consumer='waveforms'")) == 1


def test_postgres_api_auth_review_versions_settings(database, monkeypatch):
    from backend.auth import bootstrap
    from backend.app import app
    from fastapi.testclient import TestClient

    monkeypatch.setattr(settings, "auto_sync", False)
    bootstrap("test-admin", "test-password")
    with TestClient(app) as client:
        assert client.get("/api/admin/monitoring").status_code == 401
        result = client.post(
            "/api/auth/login",
            json={"username": "test-admin", "password": "test-password"},
        )
        assert result.status_code == 200
        client.headers["X-CSRF-Token"] = result.json()["csrf"]
        station = client.post(
            "/api/stations",
            json={
                "network": "XX",
                "station": "TEST",
                "latitude": 0,
                "longitude": 0,
                "enabled": True,
            },
        )
        assert station.status_code == 200, station.text
        event = client.post(
            "/api/events",
            json={
                "origin_time": "2026-01-01T00:00:00Z",
                "latitude": 0,
                "longitude": 0,
                "depth_km": 5,
                "magnitude": 4,
            },
        ).json()
        result = client.post(
            "/api/events/" + event["id"] + "/picks",
            json={
                "station_id": "XX.TEST.",
                "phase": "Pg",
                "time": "2026-01-01T00:00:01Z",
                "reason": "test annotation",
            },
        )
        assert result.status_code == 200, result.text
        result = client.delete(
            "/api/picks/" + result.json()["id"] + "?version=1&reason=testing"
        )
        assert result.status_code == 200, result.text
        config = client.get("/api/settings").json()["runtime"]
        result = client.put(
            "/api/settings",
            json={"revision": config["revision"], "config": config["config"]},
        )
        assert result.status_code == 200, result.text
        assert (
            client.put(
                "/api/settings",
                json={"revision": config["revision"], "config": config["config"]},
            ).status_code
            == 409
        )
        assert client.get("/api/events").status_code == 200
        assert client.get("/api/overview").status_code == 200


def test_real_jetstream_ack_redelivery_and_broker_restart(database, monkeypatch):
    binary = shutil.which("nats-server")
    if not binary:
        pytest.skip("nats-server required")
    p = port()
    monkeypatch.setattr(settings, "nats_url", f"nats://127.0.0.1:{p}")
    monkeypatch.setattr(settings, "nats_token", "")
    args = [
        binary,
        "-js",
        "-sd",
        str(database / "nats"),
        "-a",
        "127.0.0.1",
        "-p",
        str(p),
    ]
    output = (database / "nats.log").open("w")
    server = subprocess.Popen(args, stdout=output, stderr=output)
    from backend.bus import session, publish_round, process, STREAM
    from backend.events import emit
    from backend.db import connect, rows
    from nats.js.api import ConsumerConfig, AckPolicy

    with connect() as con:
        emit(
            con,
            "seismicx.picks.completed",
            {
                "jobs": [
                    {
                        "id": "deterministic-job",
                        "payload": {"_configuration": {}, "station_ids": []},
                    }
                ]
            },
        )

    async def check():
        nonlocal server
        await asyncio.sleep(0.3)
        nc, js = await session()
        sub = await js.pull_subscribe(
            "seismicx.picks.completed",
            durable="test",
            stream=STREAM,
            config=ConsumerConfig(ack_policy=AckPolicy.EXPLICIT, ack_wait=0.3),
        )
        from backend.adapters.jetstream import JetStreamBus

        sent, errors = await publish_round(JetStreamBus(nc, js))
        assert sent == 1 and not errors
        message = (await sub.fetch(1, timeout=2))[0]
        process("association", message.data)  # crash before ack
        await nc.close()
        server.terminate()
        server.wait(10)
        server = subprocess.Popen(args, stdout=output, stderr=output)
        await asyncio.sleep(0.5)
        nc, js = await session()
        sub = await js.pull_subscribe(
            "seismicx.picks.completed", durable="test", stream=STREAM
        )
        redelivery = (await sub.fetch(1, timeout=3))[0]
        process("association", redelivery.data)
        await redelivery.ack_sync()
        assert len(rows("SELECT * FROM jobs")) == 1
        info = await sub.consumer_info()
        assert info.num_ack_pending == 0
        assert (await js.stream_info(STREAM)).state.messages == 0
        await nc.close()

    try:
        asyncio.run(check())
    finally:
        server.terminate()
        server.wait(10)
        output.close()


def test_wal_archive_refuses_conflict_and_survives_repeat(tmp_path):
    from deploy.infra.archive_wal import archive

    source = tmp_path / "wal"
    source.write_bytes(b"committed bytes")
    destination = tmp_path / "archive"
    name = "000000010000000000000001"
    archive(source, destination, name)
    archive(source, destination, name)
    source.write_bytes(b"different bytes")
    with pytest.raises(RuntimeError):
        archive(source, destination, name)
    assert (destination / name).read_bytes() == b"committed bytes"


def test_qmark_translation_preserves_literals():
    from backend.postgres import sql

    assert (
        sql(
            "SELECT '?' AS literal, ? AS value, end FROM waveform_files WHERE path LIKE '%wave%'"
        )
        == "SELECT '?' AS literal, %s AS value, \"end\" FROM waveform_files WHERE path LIKE '%%wave%%'"
    )


def test_dead_letter_quarantine_and_explicit_replay(database):
    from backend.db import connect, rows
    from backend.events import emit
    from backend.bus import dead_letter, pending
    from backend import db
    from scripts.replay_message import replay

    with connect() as con:
        mid = emit(con, "seismicx.picks.completed", {"jobs": []})
    message = rows("SELECT payload FROM outbox WHERE id=?", (mid,))[0][
        "payload"
    ].encode()
    dead_letter("association", message, ValueError("invalid"), 8)
    assert not pending(db)
    failure = rows("SELECT * FROM message_failures")[0]
    assert replay("association", failure["message_id"], "verified repair") == mid
    assert len(pending(db)) == 1
    assert not rows("SELECT * FROM message_failures")
    assert len(rows("SELECT * FROM audit WHERE entity='message'")) == 1


def test_postgres_worker_leases_allow_competition_without_stealing(database):
    from concurrent.futures import ThreadPoolExecutor
    from backend import db
    from backend.jobs import enqueue_in_transaction
    from backend.job_leases import claim_next, fence, LeaseLost

    with db.connect() as con:
        for i in range(24):
            enqueue_in_transaction(con, "detect", {}, f"parallel-{i}")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(claim_next, [f"node-{i}" for i in range(24)]))
    assert len({r[0]["id"] for r in results}) == 24
    assert claim_next("late-node") is None
    job, old = results[0]
    with db.connect() as con:
        con.execute("UPDATE job_claims SET expires_at=0 WHERE job_id=?", (job["id"],))
    _, current = claim_next("replacement-node")
    with pytest.raises(LeaseLost), db.connect() as con:
        fence(con, old)
    with db.connect() as con:
        fence(con, current)
    assert len(db.rows("SELECT id FROM jobs WHERE status='running'")) == 24


def test_sqlite_to_postgres_preserves_new_contract_state(database, monkeypatch):
    from backend import db
    from backend.auth import init_auth
    from deploy.infra.migrate import migrate

    source = database / "sqlite-source"
    source.mkdir()
    target_url = settings.database_url
    with monkeypatch.context() as local:
        local.setattr(settings, "database_url", "")
        local.setattr(settings, "data_dir", source)
        local.setattr(settings, "queue_backend", "local")
        db.init_db()
        init_auth()
        from backend.auth import bootstrap

        user = bootstrap("migrated-owner", "fixture-password")
        with db.connect() as con:
            con.execute(
                "INSERT INTO admin_user_sessions VALUES (?,?,?,?)",
                ("old-session", user["id"], "old-csrf", 9999999999),
            )
            con.execute(
                "INSERT INTO events(id,origin_time,latitude,longitude,depth_km,source,updated_at) VALUES ('migration-event','2026-10-04T00:00:00Z',0,0,1,'test','now')"
            )
            con.execute(
                "INSERT INTO jobs(id,kind,payload,created_at,updated_at) VALUES ('migration-job','detect','{}','now','now')"
            )
            con.execute(
                "INSERT INTO job_claims VALUES ('migration-job','node','token',0,1,0)"
            )
            con.execute(
                "INSERT INTO job_artifacts VALUES ('migration-job','token','sxobj:///sha256/ab/fixture','now')"
            )
    assert settings.database_url == target_url
    report = migrate(source / "seismicx.sqlite3")
    assert report["ok"]
    assert report["tables"]["job_artifacts"]["rows"] == 1
    assert report["tables"]["outbox"]["rows"] == 1
    assert db.one("SELECT owner FROM job_claims")["owner"] == "node"
    assert db.one("SELECT username,role FROM admin_users") == {
        "username": "migrated-owner",
        "role": "owner",
    }
    assert not db.rows("SELECT * FROM admin_user_sessions")
    assert report["sessions_revoked"]


def test_postgres_accounts_legacy_upgrade(database, monkeypatch):
    from test_accounts import legacy_upgrade_invariants

    monkeypatch.setattr(settings, "auto_sync", False)
    legacy_upgrade_invariants()


def test_postgres_accounts_concurrency(database):
    from test_accounts import race_invariants

    race_invariants()


def test_postgres_streaming_takeover_fences_old_nodes(database):
    from test_stream_cluster import ownership_invariants, takeover_checkpoint_invariants

    ownership_invariants()
    takeover_checkpoint_invariants()
