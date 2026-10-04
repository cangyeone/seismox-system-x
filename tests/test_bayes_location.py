"""Fictitious coordinates only: independent contracts, actual sampler and replacement fencing."""

from datetime import datetime, timezone, timedelta
import json
from types import SimpleNamespace
import numpy as np
import pytest
from backend.config import settings
from backend.db import init_db
from backend.runtime_settings import Location
from backend.location.contract import ModelContract, validate_selection
from backend.location.coordinates import Coordinates, within


def contract(mode="geographic", **changes):
    base = dict(
        coordinate_mode=mode,
        source_bounds=[[-0.3, 0.3], [-0.3, 0.3], [0, 30]],
        receiver_bounds=[[-0.3, 0.3], [-0.3, 0.3], [-2, 2]],
        phase_definition="first_arrival",
    )
    if mode == "projected":
        base.update(
            source_bounds=[[-35, 35], [-35, 35], [0, 30]],
            receiver_bounds=[[-35, 35], [-35, 35], [-2, 2]],
            projection={"kind": "AEQD", "lon0": 0, "lat0": 0},
        )
    return ModelContract(**{**base, **changes})


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    for key, val in dict(
        data_dir=tmp_path,
        database_url="",
        object_backend="local",
        object_root=None,
        queue_backend="local",
        nats_url="",
        auto_sync=False,
    ).items():
        monkeypatch.setattr(settings, key, val)
        if val is not None:
            monkeypatch.setenv(
                "SEISMICX_" + key.upper(),
                str(val).lower() if isinstance(val, bool) else str(val),
            )
    init_db()
    return tmp_path


@pytest.fixture
def neural():
    torch = pytest.importorskip("torch")
    pytest.importorskip("pyproj")
    from backend.location.upstream import load

    if not (settings.bayes_location_dir / "bayesloc/locator.py").exists():
        pytest.skip("Install pinned Bayes Location for numerical validation")
    load()
    torch.set_num_threads(1)
    return torch


def checkpoint(path, mode, neural, **changes):
    from backend.location.models import make_model

    meta = contract(mode, **changes)
    model = make_model(meta, 8)
    neural.save(
        {
            "format": "seismicx-travel-time-v1",
            "architecture": meta.architecture,
            "contract": meta.model_dump(mode="json"),
            "hidden_dim": 8,
            "model_state": model.state_dict(),
        },
        path,
    )
    return meta


def test_contract_does_not_mix_degrees_kilometres_or_projection():
    with pytest.raises(ValueError, match="不能携带"):
        contract(projection={"lon0": 0, "lat0": 0})
    with pytest.raises(ValueError, match="必须绑定"):
        contract("projected", projection=None)
    with pytest.raises(ValueError, match="递增"):
        contract(source_bounds=[[179, -179], [-1, 1], [0, 30]])
    values = Location(method="bayes", coordinate_mode="projected").model_dump()
    record = {"contract": contract("projected").model_dump()}
    validate_selection(values, record)
    values["projection_lon0"] = 1
    with pytest.raises(ValueError, match="投影参数"):
        validate_selection(values, record)
    values["coordinate_mode"] = "geographic"
    with pytest.raises(ValueError, match="坐标类型"):
        validate_selection(values, record)


@pytest.mark.parametrize("kind", ["AEQD", "UTM"])
def test_projection_metre_km_offsets_inverse_and_signed_elevation(kind):
    pytest.importorskip("pyproj")
    proj = {
        "kind": kind,
        "lon0": 0,
        "lat0": 0,
        "zone": 31,
        "x_offset_km": -200,
        "y_offset_km": 3,
    }
    bounds = [[-1000, 1000], [-1000, 1000], [-3, 30]]
    meta = contract(
        "projected", projection=proj, source_bounds=bounds, receiver_bounds=bounds
    )
    frame = Coordinates(meta)
    geo = np.array([[0.12, -0.14, -0.7], [-0.1, 0.1, 0.2], [0, 0, 0]])
    projected = frame.from_geographic(geo, station=True)
    np.testing.assert_allclose(frame.to_geographic(projected), geo, atol=1e-7)
    assert projected[0, 2] == -0.7
    if kind == "AEQD":
        np.testing.assert_allclose(projected[2], [200, -3, 0], atol=1e-8)
    with pytest.raises(ValueError, match="训练范围"):
        within(projected * 1000, meta.receiver_bounds, "receiver")


@pytest.mark.parametrize("mode", ["geographic", "projected"])
def test_models_take_declared_inputs_and_have_disjoint_weight_names(
    neural, tmp_path, mode
):
    from backend.location.models import load_checkpoint, SamplerModel, predict

    path = tmp_path / "time.pt"
    meta = checkpoint(path, mode, neural)
    model, _, _ = load_checkpoint(path)
    r = np.array([[0.1, 0.1, -0.2]])
    s = np.array([[0, 0, 5.0]])
    frame = Coordinates(meta)
    wrapped = SamplerModel(model, frame)
    actual = (
        wrapped(
            neural.tensor(frame.to_solver(r), dtype=neural.float32),
            neural.tensor(frame.to_solver(s), dtype=neural.float32),
        )
        .detach()
        .numpy()
    )
    np.testing.assert_allclose(actual, predict(model, meta, r, s), rtol=1e-5)
    assert all(
        k.startswith("net_geographic" if mode == "geographic" else "net_merge")
        for k in model.state_dict()
    )
    with pytest.raises(ValueError, match="训练范围"):
        predict(model, meta, [[1000, 0, 0]], s)
    payload = neural.load(path, weights_only=True)
    payload["contract"] = contract(
        "projected" if mode == "geographic" else "geographic"
    ).model_dump(mode="json")
    neural.save(payload, path)
    with pytest.raises(ValueError, match="不能互换"):
        load_checkpoint(path)


def test_registration_ids_immutable_and_jobs_pin_model(isolated, neural):
    from backend.location.registry import register, listing
    from backend.runtime_settings import RuntimeConfig, UpdateConfig, save, task_config

    path = isolated / "first.pt"
    checkpoint(path, "geographic", neural)
    first = register(path, "geo-1", "Fictitious model")
    cfg = RuntimeConfig()
    cfg.location = Location(method="bayes", geographic_model_id="geo-1")
    snap = save(UpdateConfig(revision=0, config=cfg), "fixture-owner")
    old = task_config({})
    checkpoint(path, "geographic", neural)
    with pytest.raises(ValueError, match="新 ID"):
        register(path, "geo-1", "replacement")
    second = register(path, "geo-2", "New fictitious model")
    assert second["sha256"] != first["sha256"]
    cfg.location.geographic_model_id = "geo-2"
    save(UpdateConfig(revision=snap["revision"], config=cfg), "fixture-owner")
    assert task_config(old)["_location_model"] == first
    assert task_config({})["_location_model"] == second
    assert all("checkpoint_ref" not in r for r in listing()["models"])


def observation_fixture():
    reference = datetime(2020, 1, 1, tzinfo=timezone.utc)
    stations = [
        {"station_id": f"XX.F{i}.", "longitude": x, "latitude": y, "elevation_m": h}
        for i, (x, y, h) in enumerate([(-0.1, 0, 700), (0, 0.1, -200), (0.1, 0, 0)])
    ]
    picks = [
        {
            "event_id": "fictional",
            "station_id": s["station_id"],
            "phase": phase,
            "pick_id": f"{i}-{phase}",
            "time": (reference + timedelta(seconds=i + t)).isoformat(),
        }
        for i, s in enumerate(stations)
        for phase, t in [("Pg", 4), ("Pn", 5), ("Sg", 7)]
    ]
    return stations, picks


def test_phase_policy_records_first_arrivals_without_changing_annotations():
    from backend.location.runner import prepare

    stations, picks = observation_fixture()
    with pytest.raises(ValueError, match="P/S"):
        prepare(stations, picks, Location().model_dump())
    values = Location(phase_policy="first_arrival").model_dump()
    event = prepare(stations, picks, values)[0]
    assert event["used_picks"] == 6 and event["input_picks"] == 9
    assert {p["phase"] for p in event["phase_choices"]} == {"Pg", "Sg"}
    assert event["geographic"][:, 2].tolist() == [-0.7, 0.2, 0]
    assert {p["phase"] for p in picks} == {"Pg", "Pn", "Sg"}
    with pytest.raises(ValueError, match="首波"):
        validate_selection(
            values, {"contract": contract(phase_definition="unspecified").model_dump()}
        )


@pytest.mark.parametrize("mode", ["geographic", "projected"])
def test_actual_sampler_recovers_fictitious_source_and_origin(neural, tmp_path, mode):
    from backend.location.runner import infer_event

    meta = contract(mode)
    frame = Coordinates(meta)
    # Test truth is used only to generate arrivals and check results, never initialization.
    xr = np.array(
        [[-15, -15, -0.7], [15, -15, 0], [15, 15, 0], [-15, 15, 0.2], [0, 0, 0]],
        dtype=np.float32,
    )
    truth = np.array([2, -3, 7], dtype=np.float32)

    class Analytic(neural.nn.Module):
        def __init__(self):
            super().__init__()
            self.anchor = neural.nn.Parameter(neural.zeros(1), requires_grad=False)

        def forward(self, r, s):
            scale = neural.tensor(frame.scale, dtype=r.dtype, device=r.device)
            distance = neural.linalg.vector_norm((r - s) * scale, dim=-1)
            return neural.stack([distance / 6, distance / 3.5], dim=-1)

    model = Analytic()
    travel = (
        model(
            neural.tensor(frame.from_solver(xr), dtype=neural.float32),
            neural.tensor(frame.from_solver(truth), dtype=neural.float32),
        )
        .detach()
        .numpy()
    )
    reference = datetime(2020, 1, 1, tzinfo=timezone.utc)
    event = {
        "event_id": "synthetic",
        "geographic": frame.to_geographic(frame.from_solver(xr)),
        "tp": travel[:, 0] - 1,
        "ts": travel[:, 1] - 1,
        "reference": reference,
        "used_picks": 9,
        "input_picks": 9,
        "phase_choices": [],
    }
    event["ts"][-1] = -12345
    values = Location(
        samples=601, burn=300, thin=7, init_steps=80, min_depth=0, max_depth=30, seed=51
    ).model_dump()
    row = infer_event(model, meta, event, values, tmp_path / "result")
    estimated = frame.to_solver(row["location_detail"]["coordinate_mean"])
    assert np.linalg.norm(estimated - truth) < 4
    actual = (
        datetime.fromisoformat(row["origin_time"].replace("Z", "+00:00")) - reference
    ).total_seconds()
    assert abs(actual + 1) < 0.8
    assert row["location_detail"]["retained_draws"] == 86
    assert len(row["location_detail"]["rhat_split"]) == 4
    assert np.isfinite(row["rms"])


@pytest.mark.parametrize("mode", ["geographic", "projected"])
def test_short_training_and_real_neural_location_pipeline(neural, isolated, mode):
    from backend.location.training import train
    from backend.location.registry import register
    from backend.location.service import locate
    import csv

    meta = contract(mode)
    frame = Coordinates(meta)
    rng = np.random.default_rng(44)
    xs = rng.uniform([-20, -20, 2], [20, 20, 20], size=(32, 3))
    xr = rng.uniform([-20, -20, -1], [20, 20, 1], size=(32, 3))
    dist = np.linalg.norm(xs - xr, axis=1)
    np.savez(
        isolated / "pairs.npz",
        xr=frame.from_solver(xr),
        xs=frame.from_solver(xs),
        tp=dist / 6,
        ts=dist / 3.5,
    )
    (isolated / "contract.json").write_text(meta.model_dump_json())
    train(
        SimpleNamespace(
            contract=isolated / "contract.json",
            pairs=isolated / "pairs.npz",
            output=isolated / "model.pt",
            device="cpu",
            validation=None,
            seed=42,
            epochs=2,
            batch_size=16,
            hidden_dim=8,
            lr=0.001,
        )
    )
    record = register(
        isolated / "model.pt", "fixture-" + mode, "Fictitious plumbing-only model"
    )
    stations, picks = observation_fixture()
    for name, data in [("stations", stations), ("picks", picks)]:
        with (isolated / (name + ".csv")).open("w") as f:
            writer = csv.DictWriter(f, fieldnames=list(data[0]))
            writer.writeheader()
            writer.writerows(data)
    values = Location(
        method="bayes",
        coordinate_mode=mode,
        phase_policy="first_arrival",
        samples=80,
        burn=40,
        thin=2,
        init_steps=2,
        pool_size=6,
        refine_top=1,
    ).model_dump()
    result = locate(
        picks=isolated / "picks.csv",
        stations=isolated / "stations.csv",
        velocity=None,
        work=isolated,
        data={
            "_configuration": {"config": {"location": values}},
            "_location_model": record,
        },
        run_skill=lambda *_: pytest.fail("Bayesian request used the old grid"),
    )[0]
    assert result["location_detail"]["model_sha256"] == record["sha256"]
    assert result["location_detail"]["posterior_ref"].startswith("sxobj:///sha256/")
    assert result["location_detail"]["coordinate_mode"] == mode
    assert result["location_detail"]["used_picks"] == 6
    # Training only two epochs is explicitly a wiring test, never an accuracy assertion.


def test_settings_require_registered_models_and_do_not_publish_private_contracts(
    isolated, neural
):
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.auth import bootstrap
    from backend.location.registry import register
    from backend.http.catalog import public_event

    bootstrap("fixture-owner", "fixture-password")
    with TestClient(app) as client:
        login = client.post(
            "/api/auth/login",
            json={"username": "fixture-owner", "password": "fixture-password"},
        ).json()
        client.headers["X-CSRF-Token"] = login["csrf"]
        settings_response = client.get("/api/settings").json()
        assert settings_response["location_models"]["models"] == []
        payload = settings_response["runtime"]
        payload.pop("updated_at")
        payload["config"]["location"]["method"] = "bayes"
        assert client.put("/api/settings", json=payload).status_code == 422
        path = isolated / "geo.pt"
        checkpoint(path, "geographic", neural)
        register(path, "fixture", "Fictitious")
        payload["config"]["location"]["geographic_model_id"] = "fixture"
        saved = client.put("/api/settings", json=payload)
        assert saved.status_code == 200, saved.text
        assert (
            client.get("/api/settings").json()["runtime"]["config"]["location"][
                "method"
            ]
            == "bayes"
        )
        client.cookies.clear()
        assert client.get("/api/settings").status_code == 401
    safe = json.loads(
        public_event(
            {
                "provenance": json.dumps(
                    {
                        "location": {
                            "posterior_ref": "private",
                            "projection": {"lon0": 0},
                        },
                        "qc": ["candidate"],
                    }
                )
            }
        )["provenance"]
    )
    assert "location" not in safe and safe["qc"] == ["candidate"]
