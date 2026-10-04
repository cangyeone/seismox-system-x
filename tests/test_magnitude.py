"""Fictitious, response-bearing signals exercise the actual skill ML subprocess."""

import json
import numpy as np
import pytest
from obspy import Stream, Trace, UTCDateTime, Inventory
from obspy.core.inventory import Network, Station, Channel, Site, Response
from backend.config import settings
from backend.db import init_db, connect, one, rows, state
from backend.magnitude_config import Magnitude
from backend.magnitudes import request, after_location, dispatch, aggregate, calculate


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    for key, val in dict(
        data_dir=tmp_path,
        database_url="",
        object_backend="local",
        object_root=None,
        queue_backend="local",
        nats_url="",
        capture_spool=False,
    ).items():
        monkeypatch.setattr(settings, key, val)
    init_db()
    with connect() as db:
        db.execute(
            "INSERT INTO events(id,origin_time,latitude,longitude,depth_km,magnitude,magnitude_type,source,status,updated_at) VALUES ('fixture','2020-01-01T00:00:00Z',0,0,5,3.2,'Mw','SeismicX','candidate','now')"
        )
    return tmp_path


def config(**kwargs):
    from backend.runtime_settings import RuntimeConfig

    policy = Magnitude(
        auto_enabled=True,
        region="R13",
        scope_south=-1,
        scope_north=1,
        scope_west=-1,
        scope_east=1,
        **kwargs,
    )
    return {"revision": 7, "config": RuntimeConfig(magnitude=policy).model_dump()}


def test_policy_requires_explicit_region_and_scope():
    assert not Magnitude().auto_enabled
    with pytest.raises(ValueError, match="区域曲线"):
        Magnitude(auto_enabled=True)
    with pytest.raises(ValueError, match="递增"):
        Magnitude(pre_filt_f3=0.001)
    with pytest.raises(ValueError):
        Magnitude(max_distance_km=1100)


def test_pending_intent_survives_queue_pressure_and_deduplicates(isolated, monkeypatch):
    from backend.jobs import enqueue_in_transaction

    monkeypatch.setattr(settings, "queue_capacity", 1)
    with connect() as db:
        enqueue_in_transaction(db, "sync", {}, "blocker")
        after_location(db, "fixture", config())
        after_location(db, "fixture", config())
    assert len(rows("SELECT key FROM state WHERE key LIKE 'magnitude:pending:%'")) == 1
    assert dispatch() == 0
    with connect() as db:
        db.execute("UPDATE jobs SET status='completed'")
    assert dispatch() == 1
    assert dispatch() == 0
    payload = json.loads(
        one("SELECT payload FROM jobs WHERE kind='magnitude'")["payload"]
    )
    assert payload["event_version"] == 1 and payload["_magnitude"]["region"] == "R13"


def test_scope_and_stale_intents_do_not_create_tasks(isolated):
    with connect() as db:
        db.execute("UPDATE events SET latitude=2")
        after_location(db, "fixture", config())
        assert not db.execute(
            "SELECT * FROM state WHERE key LIKE 'magnitude:pending:%'"
        ).fetchone()
        db.execute("UPDATE events SET latitude=0")
        after_location(db, "fixture", config())
        db.execute("UPDATE events SET version=2")
    assert dispatch() == 0
    assert not rows("SELECT * FROM state WHERE key LIKE 'magnitude:pending:%'")


def test_kind_claim_and_crash_retry_keep_magnitude_isolated(isolated):
    from backend.jobs import enqueue_in_transaction
    from backend.job_leases import claim_next, fence, LeaseLost

    with connect() as db:
        enqueue_in_transaction(db, "magnitude", {}, "ml")
        enqueue_in_transaction(db, "detect", {}, "detect")
    assert claim_next("science", ("detect", "relocate", "sync"))[0]["id"] == "detect"
    old = claim_next("ml-worker", ("magnitude",))[1]
    with connect() as db:
        db.execute("UPDATE job_claims SET expires_at=0 WHERE job_id='ml'")
    assert claim_next("ml-restarted", ("magnitude",))[0]["id"] == "ml"
    with pytest.raises(LeaseLost), connect() as db:
        fence(db, old)


def test_request_pins_parameters_and_inventory(isolated):
    state("magnitude:inventory", {"ref": "test-ref"})
    data = request({"event_id": "fixture"}, configuration=config())
    state("magnitude:inventory", {"ref": "new-ref"})
    assert data["_inventory"]["ref"] == "test-ref"
    assert data["configuration_revision"] == 7
    assert data["_magnitude"]["region"] == "R13"


def test_station_qc_never_uses_raw_counts_or_duplicate_sites():
    def row(s, ml, **kw):
        return dict(
            station_id=s,
            ml=ml,
            max_amp_e_um=10,
            max_amp_n_um=10,
            distance_km=10,
            quality="seedtools_response_simulated_um",
            **kw,
        )

    values = [row("XX.A.", 2), row("XX.B.", 2.2), row("XX.C.", 5), row("XX.A.10", 2.1)]
    values.append({**row("XX.D.", 2), "quality": "raw_scaled_um"})
    values.append({**row("XX.E.", 2), "max_amp_n_um": ""})
    ml, used, rejected = aggregate(values, Magnitude())
    assert ml == pytest.approx(2.1) and len(used) == 2 and len(rejected) == 4


def signal_fixture(folder, n=3, scale=1):
    from backend.storage_refs import put_file

    origin = UTCDateTime("2020-01-01")
    inv = Inventory([], source="fictitious response for plumbing validation")
    for i in range(n):
        name = f"F{i}"
        station = Station(
            code=name,
            latitude=0,
            longitude=0.1 + i * 0.005,
            elevation=0,
            site=Site("Fictitious"),
        )
        stream = Stream()
        for component in ("E", "N"):
            ch = Channel(
                code="BH" + component,
                location_code="",
                latitude=0,
                longitude=0.1 + i * 0.005,
                elevation=0,
                depth=0,
                azimuth=90 if component == "E" else 0,
                dip=0,
                sample_rate=100,
                start_date=origin - 3600,
                end_date=origin + 3600,
            )
            ch.response = Response.from_paz(
                zeros=[],
                poles=[],
                stage_gain=1e6,
                stage_gain_frequency=1,
                input_units="M/S",
                output_units="COUNTS",
            )
            station.channels.append(ch)
            t = np.arange(8001) / 100 - 30
            samples = (
                scale
                * 1e4
                * np.sin(2 * np.pi * 2.3 * t + 0.23)
                * np.exp(-(((t - 11) / 1.7) ** 2))
            )
            stream += Trace(
                samples.astype(np.float64),
                header=dict(
                    network="XX",
                    station=name,
                    location="",
                    channel="BH" + component,
                    sampling_rate=100,
                    starttime=origin - 30,
                ),
            )
        inv.networks.append(Network(code="XX", stations=[station]))
        path = folder / f"{name}.mseed"
        stream.write(str(path), format="MSEED")
        ref = put_file(path)
        with connect() as db:
            db.execute(
                "INSERT INTO stations(id,network,station,latitude,longitude,provider,updated_at) VALUES (?,?,?,0,?,'GEOFON','now')",
                (f"XX.{name}.", "XX", name, station.longitude),
            )
            db.execute(
                "INSERT INTO picks(id,event_id,station_id,phase,time,method,waveform_path) VALUES (?,'fixture',?,'Sg',?,'synthetic',?)",
                (f"p{i}", f"XX.{name}.", str(origin + 10), ref),
            )
    path = folder / "responses.xml"
    inv.write(str(path), format="STATIONXML")
    from backend.magnitude_io import import_inventory

    import_inventory(path)
    return inv


@pytest.fixture
def skill():
    if not (settings.skill_dir / "scripts/seismicx_catalog.py").exists():
        pytest.skip("Install pinned catalog skill for real ML integration")
    from backend.edge.picker import skill_module

    return skill_module()


def test_real_skill_response_ml_and_replay_do_not_overwrite_twice(
    isolated, skill, monkeypatch
):
    from backend.algorithms import run_skill

    signal_fixture(isolated)
    # All bytes and responses must come from saved event evidence in this test.
    monkeypatch.setattr(
        "backend.magnitude_io.download",
        lambda *a, **k: pytest.fail("unexpected waveform download"),
    )
    data = request({"event_id": "fixture"}, configuration=config())
    result = calculate("actual-skill", data, lambda _: None, run_skill=run_skill)
    report = result["calculation"]
    assert report["status"] == "computed" and report["stations"] == 3, report
    assert all(
        float(s["max_amp_e_um"]) > 0 and float(s["period_n_s"]) > 0
        for s in report["station_results"]
    )
    assert (
        one("SELECT magnitude_type FROM events WHERE id='fixture'")["magnitude_type"]
        == "ML"
    )
    assert report["diagnostics_ref"].startswith("sxobj:///")
    version = one("SELECT version FROM events WHERE id='fixture'")["version"]
    calculate(
        "actual-skill",
        data,
        lambda _: None,
        run_skill=lambda *_: pytest.fail("replayed calculation"),
    )
    assert one("SELECT version FROM events WHERE id='fixture'")["version"] == version
    # A tenfold physical signal must increase ML by one, with the same response.
    from obspy import read
    from backend.storage_refs import put_file

    for path in isolated.glob("F*.mseed"):
        waves = read(str(path))
        for trace in waves:
            trace.data *= 10
        waves.write(str(path), format="MSEED")
        ref = put_file(path)
        with connect() as db:
            db.execute(
                "UPDATE picks SET waveform_path=? WHERE station_id=?",
                (ref, f"XX.{path.stem}."),
            )
    with connect() as db:
        db.execute("UPDATE events SET version=version+1 WHERE id='fixture'")
    scaled = calculate(
        "scaled",
        request({"event_id": "fixture"}, configuration=config()),
        lambda _: None,
        run_skill=run_skill,
    )
    assert scaled["magnitude"] - result["magnitude"] == pytest.approx(1, abs=0.002)


def test_one_bad_station_isolated_and_concurrent_edit_wins(
    isolated, skill, monkeypatch
):
    from backend.algorithms import run_skill
    from backend.magnitude_io import prepare_station

    signal_fixture(isolated)

    def partially_fails(s, *a, **kw):
        if s["station"] == "F2":
            raise OSError("fixture response unavailable")
        return prepare_station(s, *a, **kw)

    monkeypatch.setattr("backend.magnitude_io.prepare_station", partially_fails)
    data = request({"event_id": "fixture"}, configuration=config())

    def modifying_engine(args, work):
        run_skill(args, work)
        with connect() as db:
            db.execute(
                "UPDATE events SET magnitude=4.6,version=version+1 WHERE id='fixture'"
            )

    result = calculate("concurrent", data, lambda _: None, run_skill=modifying_engine)
    assert result["status"] == "stale"
    assert one("SELECT magnitude FROM events WHERE id='fixture'")["magnitude"] == 4.6
    report = json.loads((isolated / "runs/concurrent/magnitude.json").read_text())
    assert report["stations"] == 2 and any(
        "unavailable" in r["reason"] for r in report["excluded"]
    )


def test_insufficient_data_preserves_original_magnitude(isolated):
    data = request({"event_id": "fixture"}, configuration=config())
    result = calculate(
        "empty",
        data,
        lambda _: None,
        run_skill=lambda *_: pytest.fail("No signal must not call skill"),
    )
    assert result["calculation"]["status"] == "insufficient"
    event = one("SELECT * FROM events WHERE id='fixture'")
    assert event["magnitude"] == 3.2 and event["magnitude_type"] == "Mw"


def test_gap_missing_response_and_clipping_are_rejected(isolated, skill):
    from backend.magnitude_io import choose_stream

    inv = signal_fixture(isolated, n=1)
    from obspy import read

    st = read(str(isolated / "F0.mseed"))
    station = one("SELECT * FROM stations LIMIT 1")
    start, end = UTCDateTime("2020-01-01") + 9.5, UTCDateTime("2020-01-01") + 15
    choose_stream(st, station, start, end, inv, Magnitude())
    for broken in (
        Stream([st[0]]),
        st.slice(end - 1, end),
        Stream([st[0].copy(), st[1].copy()]),
    ):
        if len(broken) == 2 and len(broken[0]) == len(st[0]):
            broken[0].data[4000:4010] = broken[0].data.max() * 2
        with pytest.raises(ValueError):
            choose_stream(broken, station, start, end, inv, Magnitude())
    with pytest.raises(ValueError):
        choose_stream(
            st, station, start, end, Inventory([], source="empty"), Magnitude()
        )
    gapped = st.copy()
    gapped[0].data = np.ma.array(
        gapped[0].data, mask=np.zeros(len(gapped[0]), dtype=bool)
    )
    gapped[0].data.mask[4000:4010] = True
    with pytest.raises(ValueError):
        choose_stream(gapped, station, start, end, inv, Magnitude())


def test_admin_endpoint_default_policy_and_public_protection(isolated):
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.auth import bootstrap

    bootstrap("fixture-owner", "fixture-password")
    with TestClient(app) as client:
        login = client.post(
            "/api/auth/login",
            json={"username": "fixture-owner", "password": "fixture-password"},
        ).json()
        client.headers["X-CSRF-Token"] = login["csrf"]
        assert client.post("/api/events/fixture/magnitude", json={}).status_code == 422
        response = client.post("/api/events/fixture/magnitude", json={"region": "R13"})
        assert response.status_code == 202, response.text
        job = client.get("/api/jobs/" + response.json()["id"])
        assert job.status_code == 200
        assert json.loads(job.json()["payload"])["_magnitude"]["region"] == "R13"
        assert (
            client.post(
                "/api/events/fixture/magnitude",
                json={"region": "R13", "_magnitude": {}},
            ).status_code
            == 422
        )
        client.cookies.clear()
        assert client.get("/api/jobs/" + response.json()["id"]).status_code == 401
