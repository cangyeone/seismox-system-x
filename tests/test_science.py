"""Science boundaries, actual shared reads, evidence quality and training leakage."""

import json
import subprocess
import sys
from types import SimpleNamespace
import numpy as np
import pytest
from obspy import Trace, UTCDateTime
from backend.config import settings
from backend.db import init_db, connect, one, now


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    for key, value in settings.model_dump().items():
        monkeypatch.setattr(settings, key, value)
    for key, value in {
        "data_dir": tmp_path,
        "database_url": "",
        "queue_backend": "auto",
        "nats_url": "",
        "auto_sync": False,
        "capture_spool": False,
        "hot_waveform_enabled": True,
        "hot_waveform_samples": 1024,
        "hot_waveform_max_mb": 1,
    }.items():
        monkeypatch.setattr(settings, key, value)
    init_db()
    return tmp_path


def trace(channel, start, count=600):
    return Trace(
        np.arange(start, start + count, dtype=np.float32),
        header={
            "network": "XX",
            "station": "TEST",
            "location": "",
            "channel": channel,
            "sampling_rate": 100,
            "starttime": UTCDateTime(start / 100),
        },
    )


def test_shared_ring_wrap_gap_and_reader_process(isolated):
    from backend.hot_waveforms import publish, read_stream

    station = {
        "id": "XX.TEST.",
        "network": "XX",
        "station": "TEST",
        "location": "",
        "channel": "BH?",
    }
    for channel in ("BHE", "BHN", "BHZ"):
        assert publish(trace(channel, 0))
        assert publish(trace(channel, 600))
    stream = read_stream(station, 2, 10)
    assert len(stream) == 3
    np.testing.assert_array_equal(
        stream[0].data, np.arange(200, 1001, dtype=np.float32)
    )
    # A separate interpreter proves this is not a process-local Python cache.
    code = f"""from pathlib import Path
from backend.config import settings
settings.data_dir=Path({str(isolated)!r});settings.hot_waveform_enabled=True
from backend.hot_waveforms import read_stream
s=read_stream({station!r},2,10)
assert len(s)==3 and s[0].data[0]==200 and s[0].data[-1]==1000
"""
    subprocess.run(
        [sys.executable, "-c", code], check=True, timeout=20, capture_output=True
    )
    assert not publish(trace("BHZ", 0))  # Old replay cannot corrupt current samples.
    assert publish(trace("BHZ", 1500))  # Gap resets only that channel.
    assert read_stream(station, 2, 10) is None  # Partial component coverage is a miss.


def test_cache_corruption_and_budget_do_not_change_archive(isolated):
    from backend.hot_waveforms import publish, status, read_stream

    for channel in ("BHE", "BHN", "BHZ"):
        publish(trace(channel, 0))
    path = next((isolated / "hot-waveforms").glob("*/*.ring"))
    with path.open("r+b") as output:
        output.write(b"broken")
    assert (
        read_stream(
            {
                "id": "XX.TEST.",
                "network": "XX",
                "station": "TEST",
                "location": "",
                "channel": "BH?",
            },
            0,
            4,
        )
        is None
    )
    for i in range(160):
        t = trace("BHZ", 0)
        t.stats.station = str(i)
        publish(t)
    assert status()["bytes"] <= 1024**2


def event_fixture():
    with connect() as con:
        con.execute(
            "INSERT INTO events(id,origin_time,latitude,longitude,depth_km,source,status,updated_at) VALUES ('event','2026-01-01T00:00:00Z',30,110,5,'SeismicX','candidate',?)",
            (now(),),
        )


def test_quality_unknown_not_earthquake_and_stale_task_is_discarded(isolated):
    from backend.science.quality import run
    from backend.runtime_settings import snapshot

    event_fixture()
    payload = {"event_id": "event", "version": 1, "_configuration": snapshot()}
    report = run("job", payload, lambda x: None)
    assert (
        report["status"] == "insufficient"
        and report["classification"]["label"] == "unknown"
    )
    with connect() as con:
        con.execute("UPDATE events SET version=2 WHERE id='event'")
    assert run("job", payload, lambda x: None) == {"status": "superseded"}
    assert (
        one("SELECT event_version FROM event_assessments WHERE event_id='event'")[
            "event_version"
        ]
        == 1
    )


def test_queue_pressure_keeps_science_requests(isolated, monkeypatch):
    from backend.science.requests import request_updates, dispatch
    from backend.jobs import enqueue

    event_fixture()
    with connect() as con:
        request_updates(con, "event")
    monkeypatch.setattr(settings, "queue_capacity", 1)
    enqueue("sync", {})
    assert dispatch(["quality"]) == 0
    assert one("SELECT count(*) AS n FROM science_requests")["n"] == 1
    with connect() as con:
        con.execute("UPDATE jobs SET status='completed'")
    assert dispatch(["quality"]) == 1
    assert dispatch(["quality"]) == 0


def test_aic_refines_raw_change_point_and_low_snr_is_not_applied(monkeypatch):
    from backend.science.refinement import aic_index, calculate
    from backend.science_config import ScienceConfig

    rng = np.random.default_rng(1)
    waves = rng.normal(0, 0.01, (3, 600))
    waves[:, 317:] = rng.normal(0, 1, (3, 283))
    assert abs(aic_index(waves, "Pg", 0.5) - 317) <= 3
    import backend.science.refinement as refinement

    monkeypatch.setattr(refinement, "window", lambda p: waves)
    monkeypatch.setattr(refinement, "snr", lambda *args: 1.1)
    result = calculate(
        {"id": "p", "version": 1, "phase": "Pg", "time": "2026-01-01T00:00:00Z"},
        ScienceConfig(),
    )
    assert not result["accepted"] and result["original_time"] == "2026-01-01T00:00:00Z"


def test_train_and_validation_never_share_an_event():
    from backend.science.training import split_events

    samples = [{"event_id": f"event-{i // 3}"} for i in range(30)]
    train, test, _ = split_events(samples)
    assert {samples[i]["event_id"] for i in train}.isdisjoint(
        {samples[i]["event_id"] for i in test}
    )
    with pytest.raises(ValueError):
        split_events(samples[:15])
    from backend.science.features import normalize

    large = np.random.default_rng(5).normal(size=(3, 600)).astype(np.float32) * 1e30
    assert np.isfinite(normalize(large)).all() and normalize(large).dtype == np.float32


def test_science_admin_auth_versions_and_model_gate(isolated):
    from fastapi.testclient import TestClient
    from backend.api_roles import create_app
    from backend.auth import bootstrap

    bootstrap("operator", "fixture-password")
    event_fixture()
    with TestClient(create_app("review")) as client:
        assert client.get("/api/science").status_code == 401
        login = client.post(
            "/api/auth/login",
            json={"username": "operator", "password": "fixture-password"},
        ).json()
        client.headers["X-CSRF-Token"] = login["csrf"]
        assert (
            client.post(
                "/api/events/event/science/quality", json={"version": 2}
            ).status_code
            == 409
        )
        assert (
            client.put(
                "/api/events/event/science/label",
                json={"version": 1, "label": "blast", "reason": "作业记录确认"},
            ).status_code
            == 200
        )
        assert one("SELECT version FROM events WHERE id='event'")["version"] == 2
        assert (
            one("SELECT label FROM event_labels WHERE event_id='event'")["label"]
            == "blast"
        )
        with connect() as con:
            con.execute(
                "INSERT INTO science_models VALUES ('model','classification','missing',?,'candidate',?)",
                (json.dumps({"metrics": {"approval_eligible": False}}), now()),
            )
        assert client.post("/api/science/models/model/approve").status_code == 422


def test_classification_training_is_candidate_and_insufficient_labels_fail(isolated):
    from backend.science.training import train_classification, run
    from backend.storage_refs import put_bytes
    from backend.science.features import RATE, SAMPLES

    samples = [
        {
            "event_id": str(i),
            "label": "earthquake" if i < 10 else "blast",
            "features": [float(i < 10), 1, 2, 3, float(i >= 10)],
        }
        for i in range(20)
    ]
    _, metrics, _ = train_classification(
        {"classification": samples}, 10, lambda x: None
    )
    assert metrics["validation_events"] == 4 and metrics["macro_f1"] > 0.9
    with pytest.raises(ValueError):
        train_classification({"classification": samples[:10]}, 1, lambda x: None)
    manifest = put_bytes(
        json.dumps(
            {
                "contract": {"rate": RATE, "samples": SAMPLES, "version": 1},
                "classification": samples,
            }
        ).encode()
    )
    with connect() as con:
        con.execute(
            "INSERT INTO training_datasets VALUES ('dataset',?,'{}',?)",
            (manifest, now()),
        )
    result = run(
        "train-job",
        {"dataset_id": "dataset", "target": "classification", "epochs": 10},
        lambda x: None,
    )
    assert result["status"] == "candidate"
    assert (
        one("SELECT status FROM science_models WHERE id=?", (result["id"],))["status"]
        == "candidate"
    )


def test_dataset_does_not_use_automatic_picks_as_labels(isolated):
    from backend.science.datasets import export

    event_fixture()
    with connect() as con:
        con.execute("UPDATE events SET status='reviewed' WHERE id='event'")
        con.execute(
            "INSERT INTO picks(id,event_id,station_id,phase,time,method) VALUES ('p','event','XX.TEST.','Pg','2026-01-01T00:00:00Z','PNSN')"
        )
    with pytest.raises(ValueError, match="人工震相"):
        export("job", {"max_events": 20}, lambda x: None)


def test_cache_publication_failure_cannot_break_capture_commit(isolated, monkeypatch):
    from obspy import Stream
    from backend.edge.archive import ArchiveBatch
    from backend import hot_waveforms

    def fail(*args):
        raise RuntimeError("cache thread allocation failure")

    monkeypatch.setattr(hot_waveforms, "publish_committed", fail)
    station = {"id": "XX.TEST.", "location": ""}
    batch = ArchiveBatch("fixture-source")
    batch.add("XX.TEST.", 1, Stream([trace("BHZ", 0)]), {"XX.TEST.": [station]})
    batch.flush()
    assert batch.count == 0
    assert one("SELECT size FROM archive_offsets")["size"] > 0
    assert (
        json.loads(
            one(
                "SELECT value FROM state WHERE key='seedlink-cursor:fixture-source:XX.TEST.'"
            )["value"]
        )["sequence"]
        == 1
    )


def test_catalog_filters_and_exports_only_use_current_quality(isolated):
    from fastapi.testclient import TestClient
    from backend.api_roles import create_app

    event_fixture()
    with connect() as con:
        con.execute("INSERT INTO event_science_index VALUES ('event',1,'pass','blast')")
    with TestClient(create_app("api")) as client:
        assert (
            client.get("/api/events?quality=pass&event_type=blast").json()["total"] == 1
        )
        assert (
            "event"
            in client.get("/api/catalog/export?quality=pass&event_type=blast").text
        )
        with connect() as con:
            con.execute("UPDATE events SET version=2 WHERE id='event'")
        assert client.get("/api/events?quality=pass").json()["total"] == 0
        assert client.get("/api/events?event_type=unknown").json()["total"] == 1
        assert "event," not in client.get("/api/catalog/export?quality=pass").text
        assert client.get("/api/events?quality=unvalidated").status_code == 422


def test_reviewed_dataset_and_cnn_training_round_trip(isolated, monkeypatch):
    pytest.importorskip("torch")
    from obspy import Stream
    from backend.edge import picker
    from backend.science.datasets import export
    from backend.science.training import run
    from backend.science.models import load_refiner
    from backend.storage_refs import read_bytes

    monkeypatch.setattr(
        picker,
        "skill_module",
        lambda: SimpleNamespace(
            select_three_components=lambda s: [
                (c, s.select(channel="BH" + c)[0]) for c in ("E", "N", "Z")
            ]
        ),
    )
    rng = np.random.default_rng(13)
    paths = []
    for i in range(8):
        stream = Stream()
        for channel in ("BHE", "BHN", "BHZ"):
            t = trace(channel, 0, 2000)
            t.data = rng.normal(0, 0.1, 2000).astype(np.float32)
            t.data[1000:] *= 15
            t.stats.starttime = UTCDateTime("2026-01-01")
            stream += t
        path = isolated / f"wave-{i}.mseed"
        stream.write(str(path), format="MSEED")
        paths.append(path)
        with connect() as con:
            con.execute(
                "INSERT INTO events(id,origin_time,latitude,longitude,depth_km,source,status,updated_at) VALUES (?,?,30,110,5,'SeismicX','reviewed',?)",
                (f"e{i}", "2026-01-01T00:00:00Z", now()),
            )
            con.execute(
                "INSERT INTO picks(id,event_id,station_id,phase,time,method,waveform_path) VALUES (?,?, 'XX.TEST.','Pg','2026-01-01T00:00:10Z','manual',?)",
                (f"p{i}", f"e{i}", str(path)),
            )
    dataset = export("dataset-job", {"max_events": 20}, lambda x: None)
    assert dataset["manual_picks"] == 8
    row = one("SELECT * FROM training_datasets WHERE id=?", (dataset["id"],))
    manifest = json.loads(read_bytes(row["manifest"]))
    assert len(manifest["samples"]) == 8
    for path in paths:
        path.unlink()  # Training uses snapshots, never circulating archives.
    trained = run(
        "train-job",
        {"dataset_id": dataset["id"], "target": "refinement", "epochs": 2},
        lambda x: None,
    )
    assert (
        trained["metrics"]["validation_events"] == 2
        and trained["status"] == "candidate"
    )
    with pytest.raises(ValueError):
        load_refiner(trained["id"])
    with connect() as con:
        con.execute(
            "UPDATE science_models SET status='approved' WHERE id=?", (trained["id"],)
        )
    model = load_refiner(trained["id"])
    import torch

    assert model(torch.zeros((1, 3, 600))).shape == (1, 600)
