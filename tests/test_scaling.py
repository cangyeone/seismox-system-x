"""Failure-oriented contracts for capture repair, swappable stores and worker fencing."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import shutil
import numpy as np
from obspy import Stream, Trace, UTCDateTime
import pytest
from backend.config import settings


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    for key, value in dict(
        data_dir=tmp_path,
        database_url="",
        capture_spool=True,
        backfill_enabled=True,
        object_backend="local",
        object_root=None,
        queue_backend="local",
        nats_url="",
        node_id="test-node",
    ).items():
        monkeypatch.setattr(settings, key, value)
    from backend import db, capture_store

    db.init_db()
    capture_store.init_db()
    with db.connect() as con:
        con.execute(
            "INSERT INTO stations(id,network,station,latitude,longitude,provider,enabled,updated_at) VALUES ('XX.TEST.','XX','TEST',0,0,'GEOFON',1,'now')"
        )
    capture_store.sync_stations()
    return tmp_path


def stream(start, duration=10, channel="BHZ"):
    return Stream(
        [
            Trace(
                np.arange(round(duration * 10), dtype=np.int32),
                header={
                    "network": "XX",
                    "station": "TEST",
                    "location": "",
                    "channel": channel,
                    "sampling_rate": 10,
                    "starttime": UTCDateTime(start),
                },
            )
        ]
    )


def test_s3_credentials_use_one_source_without_mixing_secrets(isolated, monkeypatch):
    boto3 = pytest.importorskip("boto3")
    from backend.adapters.object_store import _s3_store

    for name in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_PROFILE",
    ):
        monkeypatch.delenv(name, raising=False)
    local = isolated / "credentials.env"
    local.write_text(
        "AWS_ACCESS_KEY_ID=fixture-local\nAWS_SECRET_ACCESS_KEY=fixture-secret\n"
    )
    monkeypatch.setitem(settings.model_config, "env_file", str(local))
    calls = []
    monkeypatch.setattr(boto3, "client", lambda *args, **kwargs: calls.append(kwargs))
    _s3_store.cache_clear()
    try:
        _s3_store("http://fixture.invalid", "us-east-1", "evidence")
        assert calls[-1]["aws_access_key_id"] == "fixture-local"
        assert calls[-1]["aws_secret_access_key"] == "fixture-secret"
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fixture-environment")
        _s3_store.cache_clear()
        _s3_store("http://fixture.invalid", "us-east-1", "evidence")
        assert calls[-1]["aws_access_key_id"] == "fixture-environment"
        assert "aws_secret_access_key" not in calls[-1]
        monkeypatch.delenv("AWS_ACCESS_KEY_ID")
        monkeypatch.setenv("AWS_PROFILE", "fixture-profile")
        _s3_store.cache_clear()
        _s3_store("http://fixture.invalid", "us-east-1", "evidence")
        assert not any(k.startswith("aws_") for k in calls[-1])
    finally:
        _s3_store.cache_clear()


def observe_gap():
    from backend import capture_store
    from backend.capture_gaps import observe, plan

    with capture_store.connect() as con:
        observe(con, [("XX.TEST.", stream(0)[0]), ("XX.TEST.", stream(15)[0])])
    assert plan(stamp=200) == 1


def test_gap_and_resume_cursor_survive_central_database_failure(isolated, monkeypatch):
    from backend import capture_store
    from backend.edge.archive import ArchiveBatch
    from backend.capture_gaps import plan

    monkeypatch.setattr(
        settings, "database_url", "postgresql://unavailable@127.0.0.1:1/no_db"
    )
    mapping = {"XX_TEST": [{"id": "XX.TEST.", "location": ""}]}
    for seq, start in enumerate((0, 15)):
        batch = ArchiveBatch("test")
        batch.add("XX_TEST", seq, stream(start), mapping)
        batch.flush()
    assert capture_store.state("seedlink-cursor:test:XX_TEST")["sequence"] == 1
    assert plan(stamp=200) == 1
    gap = capture_store.rows("SELECT * FROM capture_gaps")[0]
    assert (gap["since_time"], gap["until_time"]) == (10, 15)
    assert len(capture_store.rows("SELECT * FROM outbox")) == 2
    capture_store.init_db()  # A collector restart does not contact PostgreSQL.
    assert len(capture_store.rows("SELECT * FROM capture_gaps")) == 1


def test_partial_repair_retries_and_does_not_fake_live_station_health(isolated):
    from backend import backfill, capture_store, db
    from backend.bus import process
    from backend.storage_refs import relay_waveform

    observe_gap()
    job = backfill.claim(stamp=200)
    result = backfill.commit_samples(job, stream(10, 2), stamp=201)
    assert result["status"] == "retry" and result["remaining"] == [[12, 15]]
    job = backfill.claim(stamp=300)
    result = backfill.commit_samples(job, stream(12, 3), stamp=301)
    assert result["status"] == "filled" and not result["remaining"]
    for row in capture_store.rows("SELECT payload FROM outbox"):
        envelope = json.loads(row["payload"])
        envelope["payload"] = relay_waveform(envelope["payload"])
        process("waveforms", json.dumps(envelope))
    assert len(db.rows("SELECT * FROM waveform_files")) == 2
    assert db.one("SELECT last_received FROM stations")["last_received"] is None
    assert not capture_store.rows("SELECT * FROM outbox")


def test_expired_repair_cannot_advance_the_checkpoint(isolated):
    from backend import backfill, capture_store
    from backend.capture_gaps import plan

    observe_gap()
    first = backfill.claim(stamp=200)
    plan(stamp=390)
    second = backfill.claim(stamp=391)
    assert second["token"] != first["token"]
    with pytest.raises(RuntimeError, match="lease expired"):
        backfill.commit_samples(first, stream(10, 5), stamp=392)
    assert not capture_store.rows("SELECT * FROM waveform_files")
    assert (
        backfill.commit_samples(second, stream(10, 5), stamp=392)["status"] == "filled"
    )


def test_gap_planner_bounds_work_and_keeps_deferred_ranges(isolated, monkeypatch):
    from backend import capture_store
    from backend.capture_gaps import observe, plan

    monkeypatch.setattr(settings, "backfill_window_seconds", 10)
    with capture_store.connect() as con:
        observe(con, [("XX.TEST.", stream(0)[0]), ("XX.TEST.", stream(100)[0])])
    assert plan(limit=1, stamp=400) == 1
    assert (
        capture_store.rows("SELECT pending_start FROM capture_channels")[0][
            "pending_start"
        ]
        == 20
    )
    assert plan(limit=1, stamp=400) == 1
    assert (
        max(
            r["until_time"] - r["since_time"]
            for r in capture_store.rows("SELECT * FROM capture_gaps")
        )
        <= 10
    )


def test_repair_http_failure_is_persistent_not_a_capture_failure(isolated, monkeypatch):
    from backend import backfill, capture_store

    observe_gap()
    from backend.liveness import beat

    beat("storage", ttl=90)
    monkeypatch.setattr(backfill.time, "time", lambda: 300)
    monkeypatch.setattr(
        backfill,
        "download",
        lambda _: (_ for _ in ()).throw(TimeoutError("upstream offline")),
    )
    assert backfill.process_one()
    row = capture_store.rows("SELECT * FROM capture_gaps")[0]
    assert row["status"] == "retry" and row["last_error"] == "TimeoutError"
    assert row["next_attempt"] > 300


def test_local_transport_redelivery_fences_stale_ack_and_backpressures(isolated):
    from backend.adapters.local_queue import LocalMessageBus

    async def run():
        bus = LocalMessageBus(
            isolated / "transport.sqlite", max_bytes=12, lease_seconds=0.03
        )
        await bus.publish("seismicx.test", b"durable", "id")
        with pytest.raises(BufferError):
            await bus.publish("seismicx.test", b"another", "overflow")
        first = await bus.receive("seismicx.test", "consumer")
        await bus.close()
        await asyncio.sleep(0.04)
        restarted = LocalMessageBus(
            isolated / "transport.sqlite", max_bytes=12, lease_seconds=3
        )
        second = await restarted.receive("seismicx.test", "consumer")
        assert second.data == b"durable" and second.attempts == 2
        await first.ack()
        with restarted.connection() as con:
            assert (
                con.execute("SELECT token FROM messages").fetchone()[0] == second.token
            )
        await second.ack()
        assert await restarted.receive("seismicx.test", "consumer") is None
        with pytest.raises(ValueError):
            await restarted.publish("seismicx.test", b"changed", "id")

    asyncio.run(run())


def test_shared_object_inputs_survive_loss_of_producer_work_directory(
    isolated, monkeypatch
):
    from backend.storage_refs import pack_picks, unpack_picks, read_bytes

    source = isolated / "producer"
    source.mkdir()
    path = source / "input.mseed"
    stream(0).write(str(path), format="MSEED")
    picks = [
        {
            "network": "XX",
            "station": "TEST",
            "location": "",
            "phase": "Pg",
            "waveform_path": str(path),
        }
    ]
    monkeypatch.setattr(settings, "object_root", isolated / "shared")
    bundle = pack_picks(picks, {"XX.TEST."})
    assert str(source) not in read_bytes(bundle).decode()
    shutil.rmtree(source)
    other = isolated / "other-node"
    other.mkdir()
    monkeypatch.setattr(settings, "data_dir", other)
    hydrated = unpack_picks(bundle, other)
    from obspy import read

    assert read(hydrated[0]["waveform_path"])[0].stats.npts == 100


def test_store_detects_corruption_and_prevents_path_escape(isolated):
    from backend.adapters.object_store import LocalObjectStore
    from backend.storage_refs import local_path

    store = LocalObjectStore(isolated / "objects")
    key = store.put(b"verified bytes")
    assert store.read(key) == b"verified bytes"
    store.path(key).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="checksum"):
        store.read(key)
    for key in ["../../private", "sha256/../secret", "/sha256/ab/" + "ab" * 32]:
        with pytest.raises(ValueError):
            store.path(key)
    with pytest.raises(ValueError):
        local_path("sxcap://test-node/../../private")
    with pytest.raises(OSError):
        local_path("sxcap://another-node/waveforms/a.mseed")


def test_scientific_claims_do_not_steal_active_jobs_and_fence_expired_owner(isolated):
    from backend import db
    from backend.jobs import enqueue_in_transaction
    from backend.job_leases import claim_next, fence, renew, LeaseLost

    with db.connect() as con:
        for i in range(12):
            enqueue_in_transaction(con, "detect", {}, str(i))
    with ThreadPoolExecutor(max_workers=6) as pool:
        claimed = list(pool.map(claim_next, [f"worker-{i}" for i in range(12)]))
    assert len({job[0]["id"] for job in claimed}) == 12
    assert claim_next("new-worker") is None
    job, original = claimed[0]
    with db.connect() as con:
        con.execute("UPDATE job_claims SET expires_at=0 WHERE job_id=?", (job["id"],))
    replacement = claim_next("replacement")[1]
    with pytest.raises(LeaseLost), db.connect() as con:
        fence(con, original)
    with pytest.raises(LeaseLost):
        renew(original)
    with db.connect() as con:
        fence(con, replacement)
    assert len(db.rows("SELECT * FROM jobs WHERE status='running'")) == 12


def test_dense_regional_partition_does_not_drop_stations_after_first_32():
    from backend.edge.realtime import regional_groups

    stations = [
        {"id": f"X.{i:03d}.", "latitude": 30, "longitude": 100} for i in range(97)
    ]
    groups = regional_groups(stations)
    assert {s for group in groups for s in group} == {s["id"] for s in stations}
    assert all(3 <= len(g) <= 32 for g in groups)


def test_s3_store_contract_with_independent_client(isolated):
    moto = pytest.importorskip("moto")
    boto3 = pytest.importorskip("boto3")
    from backend.adapters.object_store import S3ObjectStore

    with moto.mock_aws():
        first = boto3.client(
            "s3",
            region_name="us-east-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
        )
        first.create_bucket(Bucket="seismicx-test")
        store = S3ObjectStore(first, "seismicx-test")
        key = store.put(b"portable evidence")
        second = boto3.client(
            "s3",
            region_name="us-east-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
        )
        recovered = S3ObjectStore(second, "seismicx-test")
        assert recovered.read(key) == b"portable evidence"
        assert recovered.put(b"portable evidence") == key
        second.put_object(Bucket="seismicx-test", Key=key, Body=b"wrong")
        with pytest.raises(ValueError, match="checksum"):
            recovered.read(key)


def test_pending_file_is_pinned_without_blocking_unrelated_expiry(
    isolated, monkeypatch
):
    import os
    from backend import capture_store
    from backend.events import emit
    from backend.waveform_storage import _storage_guard

    monkeypatch.setattr(settings, "edge_enabled", True)
    monkeypatch.setattr(settings, "waveform_retention_hours", 1)
    folder = isolated / "waveforms"
    folder.mkdir()
    protected, expired = folder / "protected.mseed", folder / "expired.mseed"
    for p in [protected, expired]:
        p.write_bytes(b"evidence")
        os.utime(p, (1, 1))
    with capture_store.connect() as con:
        emit(
            con,
            "seismicx.waveform.ready",
            {
                "segments": {
                    str(protected): {"offset": 0, "length": 8, "sha256": "fixture"}
                },
                "indexes": [],
            },
            "pending",
        )
    _storage_guard()
    assert protected.exists() and not expired.exists()
    with capture_store.connect() as con:
        con.execute("DELETE FROM outbox WHERE id='pending'")
    assert not capture_store.rows("SELECT * FROM capture_file_pins")
    _storage_guard()
    assert not protected.exists()


def test_sqlite_event_outbox_rolls_back_and_local_pipeline_is_private(isolated):
    from backend import db
    from backend.pipeline_status import snapshot

    with pytest.raises(RuntimeError), db.connect() as con:
        con.execute(
            "INSERT INTO events(id,origin_time,latitude,longitude,depth_km,source,updated_at) VALUES ('rolled-back','now',0,0,1,'fixture','now')"
        )
        raise RuntimeError("abort")
    assert not db.rows("SELECT * FROM outbox")
    with db.connect() as con:
        con.execute(
            "INSERT INTO events(id,origin_time,latitude,longitude,depth_km,source,updated_at) VALUES ('committed','now',0,0,1,'fixture','now')"
        )
    envelope = json.loads(db.one("SELECT payload FROM outbox")["payload"])
    assert envelope["id"] == db.one("SELECT id FROM outbox")["id"]
    assert envelope["partition_key"] == "committed"
    assert snapshot()["queue"]["backend"] == "local"
    from fastapi.testclient import TestClient
    from backend.app import app

    with TestClient(app) as client:
        assert client.get("/api/admin/pipeline").status_code == 401


def test_failed_worker_does_not_complete_after_lease_replacement(isolated, monkeypatch):
    from backend import db, worker
    from backend.jobs import enqueue_in_transaction
    from backend.job_leases import claim_next

    with db.connect() as con:
        enqueue_in_transaction(con, "detect", {}, "lease-test")

    def replaced(job_id, data, progress):
        with db.connect() as con:
            con.execute("UPDATE job_claims SET expires_at=0 WHERE job_id=?", (job_id,))
        assert claim_next("replacement")[0]["id"] == job_id
        progress("stale output")
        raise AssertionError("stale worker was allowed to continue")

    monkeypatch.setattr("backend.algorithms.detect", replaced)
    assert worker.process_one("original")
    job = db.one("SELECT * FROM jobs WHERE id='lease-test'")
    assert job["status"] == "running" and job["progress"] == ""
    assert not db.rows("SELECT * FROM job_artifacts")


def test_schema_expansion_rejects_destructive_or_in_place_changes():
    from deploy.infra.schema_expansion import validate

    old = "CREATE TABLE IF NOT EXISTS legacy(id TEXT PRIMARY KEY);\n"
    assert (
        validate(
            old,
            old
            + "CREATE TABLE IF NOT EXISTS next(id TEXT PRIMARY KEY);\nCREATE INDEX IF NOT EXISTS next_index ON next(id);",
        )
        == 2
    )
    for new in [
        old.replace("TEXT", "INTEGER"),
        old + "DROP TABLE legacy;",
        old + "DELETE FROM legacy;",
        old + "ALTER TABLE legacy ADD COLUMN value TEXT;",
    ]:
        with pytest.raises(ValueError):
            validate(old, new)
