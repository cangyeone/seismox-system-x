import json
from datetime import datetime, timezone
from types import SimpleNamespace, ModuleType
import sys
import numpy as np
import pytest
from backend.edge.sliding import SlidingStation, WindowSpec
from backend.edge.stream_input import text_time


def probabilities(length, *picks):
    out = np.zeros((5, length), np.float32)
    for phase, sample, score in picks:
        out[phase + 1, sample] = score
    return out


def test_new_samples_drive_windows_and_keep_history_unchanged():
    s = SlidingStation(WindowSpec(10240, 1024))
    waves = np.random.default_rng(3).normal(size=(12288, 3)).astype(np.float32)
    s.append(0, waves[:10239])
    assert not s.ready
    s.append(10239, waves[10239:10240])
    assert s.ready
    np.testing.assert_array_equal(s.model_input(), waves[:10240].T)
    s.accept(probabilities(10240))
    assert len(s.buffer) == 9216 and s.next_start == 1024
    s.append(10240, waves[10240:11263])
    assert not s.ready
    s.append(11263, waves[11263:11264])
    assert s.ready
    np.testing.assert_array_equal(s.model_input(), waves[1024:11264].T)
    s.append(11200, waves[11200:11264])  # replayed packet cannot shift cursor
    assert s.end == 11264


def test_overlap_prefers_later_higher_probability_and_does_not_flush_tail():
    s = SlidingStation(WindowSpec(1024, 256, 20))
    s.append(0, np.ones((1024, 3)))
    assert s.accept(probabilities(1024, (0, 800, 0.6))) == []
    for start in (256, 512):
        s.append(s.end, np.ones((256, 3)))
        assert s.accept(probabilities(1024, (0, 802 - start, 0.9))) == []
    s.append(s.end, np.ones((256, 3)))
    fixed = s.accept(probabilities(1024, (0, 802 - 768, 0.8)))
    assert len(fixed) == 1 and fixed[0][:2] == (0, 802)
    assert fixed[0][2] == pytest.approx(0.9)
    assert s.provisional_count == 0
    assert all(not p for p in s.pending)


def test_nms_transitive_component_cannot_change_an_already_fixed_pick():
    s = SlidingStation(WindowSpec(1024, 256, 100))
    s.append(0, np.ones((1024, 3)))
    # All are connected, so the oldest candidate cannot be fixed yet.
    assert (
        s.accept(probabilities(1024, (0, 100, 0.7), (0, 190, 0.8), (0, 280, 0.9))) == []
    )
    s.append(s.end, np.ones((256, 3)))
    picks = s.accept(probabilities(1024, (0, 370 - 256, 0.95)))
    assert {(p[0], p[1]) for p in picks} == {(0, 190), (0, 370)}


def test_checkpoint_restart_replays_input_without_losing_overlap_or_phases():
    spec = WindowSpec(1024, 256, 20)
    first = SlidingStation(spec)
    first.append(0, np.ones((1024, 3)))
    first.accept(probabilities(1024, (0, 500, 0.7), (1, 500, 0.8)))
    second = SlidingStation(spec, json.loads(json.dumps(first.checkpoint())))
    assert second.next_start == 256 and len(second.buffer) == 0
    for candidate in (first, second):
        candidate.append(candidate.end, np.ones((1024 - len(candidate.buffer), 3)))
        assert candidate.accept(probabilities(1024)) == []  # inclusive gap guard
        candidate.append(candidate.end, np.ones((256, 3)))
    assert first.accept(probabilities(1024)) == second.accept(probabilities(1024))


def test_gaps_discard_only_provisional_results_without_zero_filling():
    s = SlidingStation(WindowSpec(1024, 256, 20))
    s.append(0, np.ones((1024, 3)))
    assert s.accept(probabilities(1024, (0, 900, 0.8))) == []
    s.append(2000, np.ones((512, 3)))
    assert not s.ready and s.next_start == 2000
    assert s.discarded_on_gap == 1 and not any(s.pending)
    with pytest.raises(ValueError):
        s.append(s.end, np.full((2, 3), np.nan))


def test_configuration_accepts_6144_and_rejects_invalid_stride_and_rate():
    from backend.runtime_settings import Picking

    assert Picking(window_samples=6144).step_samples == 1024
    assert Picking(sampling_mode="native").sampling_mode == "native"
    assert text_time(1000, 100) == "1970-01-01T00:00:10.000000Z"
    for update in (
        {"window_samples": 6000},
        {"step_samples": 11000},
        {"sample_rate_hz": 0},
    ):
        with pytest.raises(ValueError):
            Picking(**update)
    assert (
        datetime.fromisoformat(text_time(1024, 40).replace("Z", "+00:00"))
        - datetime.fromtimestamp(0, timezone.utc)
    ).total_seconds() == 25.6


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    from backend.config import settings
    from backend.db import init_db

    for name, value in {
        "data_dir": tmp_path,
        "database_url": "",
        "queue_backend": "auto",
        "nats_url": "",
        "capture_spool": False,
    }.items():
        monkeypatch.setattr(settings, name, value)
    init_db()
    return tmp_path


def write_stream(root, monkeypatch, rate=40, gap=False, offset=0.007):
    from obspy import Stream, Trace, UTCDateTime
    from backend.db import connect
    from backend.edge import picker

    monkeypatch.setattr(
        picker,
        "skill_module",
        lambda: SimpleNamespace(
            select_three_components=lambda st: [
                (c, st.select(channel="HH" + c)[0]) for c in "ENZ"
            ]
            if all(st.select(channel="HH" + c) for c in "ENZ")
            else []
        ),
    )
    stream = Stream()
    stamp = 1700000000 + offset
    for i, component in enumerate("ENZ"):
        tr = Trace(
            np.arange(8000, dtype=np.float32) + i * 10000,
            header={
                "network": "XX",
                "station": "ONE",
                "location": "",
                "channel": "HH" + component,
                "starttime": UTCDateTime(stamp),
                "sampling_rate": rate,
            },
        )
        if gap:
            stream += tr.copy().trim(endtime=tr.stats.starttime + 29)
            stream += tr.copy().trim(starttime=tr.stats.starttime + 35)
        else:
            stream += tr
    path = root / "waves.mseed"
    stream.write(str(path), format="MSEED")
    with connect() as con:
        con.execute(
            "INSERT INTO waveform_files VALUES (?,?,?,?,?,?)",
            (
                str(path),
                "XX.ONE.",
                str(stream[0].stats.starttime),
                str(stream[-1].stats.endtime),
                "test",
                "2026-01-01",
            ),
        )
    station = {
        "id": "XX.ONE.",
        "network": "XX",
        "station": "ONE",
        "location": "",
        "channel": "HH?",
    }
    return station, stamp


def test_native_rate_never_calls_resampling_and_preserves_actual_samples(
    isolated, monkeypatch
):
    from obspy import Trace
    from backend.edge.stream_input import read_samples, source_clock

    station, stamp = write_stream(isolated, monkeypatch)
    rate, origin = source_clock(station)
    assert rate == 40
    monkeypatch.setattr(
        Trace, "resample", lambda *a, **k: pytest.fail("native resampled")
    )
    monkeypatch.setattr(
        Trace, "interpolate", lambda *a, **k: pytest.fail("native interpolated")
    )
    start = round((stamp - origin) * rate) + 100
    actual, data = read_samples(
        station, start, start + 1024, rate, native=True, origin=origin
    )
    assert actual == start and len(data) == 1024
    np.testing.assert_array_equal(data[:, 0], np.arange(100, 1124))
    assert datetime.fromisoformat(
        text_time(actual, rate, origin).replace("Z", "+00:00")
    ).timestamp() == pytest.approx(stamp + 2.5, abs=1e-6)


def test_rate_conversion_is_explicit_and_gaps_are_never_filled(isolated, monkeypatch):
    from backend.edge.stream_input import read_samples

    station, stamp = write_stream(isolated, monkeypatch, gap=True, offset=0)
    start = int((stamp + 20) * 100)
    actual, data = read_samples(station, start, start + 4000, 100)
    assert actual == start and len(data) < 1000  # stops before the real gap
    actual, later = read_samples(
        station, int((stamp + 30) * 100), int((stamp + 60) * 100), 100
    )
    assert actual >= int((stamp + 37) * 100) and len(later) > 1000


def test_commit_is_idempotent_and_checkpoint_survives_restart(isolated):
    from backend.edge.stream_worker import StreamingWorker
    from backend.db import rows

    w = StreamingWorker()
    s = SlidingStation(WindowSpec(1024, 256, 20, sample_rate=40))
    s.append(100000, np.ones((1024, 3)))
    fixed = s.accept(probabilities(1024, (0, 100, 0.9)))
    entry = {
        "station": {"id": "XX.ONE."},
        "buffer": s,
        "contract": {"diff": True, "sampling_mode": "native"},
    }
    assert w.commit([entry], [fixed]) == 1
    assert w.commit([entry], [fixed]) == 0
    found = rows("SELECT * FROM realtime_picks")
    assert found[0]["time"] == text_time(100100, 40)
    assert "40Hz" in found[0]["run"]
    from backend.edge.checkpoints import read

    saved = read("XX.ONE.")
    assert saved["checkpoint"]["next_start"] == 100256


def test_stations_are_combined_in_one_batch_and_no_new_samples_do_not_infer(
    isolated, monkeypatch
):
    from backend.edge import stream_worker as module
    from backend.edge import picker
    from backend.runtime_settings import RuntimeConfig
    from backend.db import connect
    from backend.config import settings

    monkeypatch.setattr(settings, "edge_input_delay_seconds", 0)
    monkeypatch.setattr(settings, "inference_backend", "cpu")
    monkeypatch.setattr(picker, "skill_module", lambda: None)
    captured = []

    class FakeEngine:
        def __init__(self, length, batch, use_diff, device):
            self.sequence, self.batch, self.use_diff = length, batch, use_diff
            self.calls, self.seconds, self.backend = 0, 0, "fixture"

        def infer(self, data):
            captured.append(data.copy())
            self.calls += 1
            return np.zeros((len(data), 5, self.sequence), np.float32)

    fake = ModuleType("backend.edge.batch_model")
    fake.BatchEngine = FakeEngine
    monkeypatch.setitem(sys.modules, "backend.edge.batch_model", fake)
    now = 1700000000
    stamp = datetime.fromtimestamp(now, timezone.utc).isoformat().replace("+00:00", "Z")
    with connect() as con:
        for i in range(3):
            con.execute(
                "INSERT INTO stations(id,network,station,latitude,longitude,enabled,last_sample,updated_at) VALUES (?,?,?,?,?,1,?,?)",
                (f"XX.S{i}.", "XX", f"S{i}", 30, 105, stamp, stamp),
            )
    monkeypatch.setattr(
        module,
        "read_samples",
        lambda s, a, b, *args, **kwargs: (
            a,
            np.full((b - a, 3), int(s["station"][-1]) + 1, np.float32),
        ),
    )
    worker = module.StreamingWorker()
    worker.clock = lambda: now
    config = {"revision": 0, "config": RuntimeConfig().model_dump()}
    result = worker.tick(config)
    assert result["processed_stations"] == 3
    assert captured[0].shape == (3, 3, 10240)
    assert [float(w[0, 0]) for w in captured[0]] == [1, 2, 3]
    count = len(captured)
    assert worker.tick(config)["windows"] == 0
    assert len(captured) == count
    now += 120
    later = datetime.fromtimestamp(now, timezone.utc).isoformat().replace("+00:00", "Z")
    with connect() as con:
        con.execute("UPDATE stations SET last_sample=?", (later,))
    result = worker.tick(config)
    assert result["windows"] == 12  # bounded catch-up: four windows per station
    assert result["backlog_windows"] > 0 and result["lagging"]
    cursors = {sid: e["buffer"].next_start for sid, e in worker.stations.items()}
    calls = len(captured)

    def delayed_component(*args, **kwargs):
        raise module.WaitingForSamples("component not arrived yet")

    monkeypatch.setattr(module, "read_samples", delayed_component)
    result = worker.tick(config)
    assert result["waiting_stations"] == 3 and result["errors"] == []
    assert {
        sid: e["buffer"].next_start for sid, e in worker.stations.items()
    } == cursors
    assert len(captured) == calls


def test_expired_raw_cursor_resumes_at_next_archived_segment(isolated, monkeypatch):
    from backend.edge.stream_input import read_samples

    station, stamp = write_stream(isolated, monkeypatch, offset=0)
    start = round((stamp - 10000) * 40)
    actual, samples = read_samples(station, start, start + 1024, 40, native=True)
    assert actual == round(stamp * 40)
    assert len(samples) == 1024
    s = SlidingStation(WindowSpec(1024, 256, 20, sample_rate=40))
    s.append(start, np.ones((1024, 3)))
    s.accept(probabilities(1024, (0, 900, 0.8)))
    s.append(actual, samples)
    assert s.discarded_on_gap == 1 and s.ready


def test_pick_and_checkpoint_rollback_together(isolated, monkeypatch):
    from contextlib import contextmanager
    from backend.edge import stream_worker as module
    from backend.db import connect, rows

    s = SlidingStation(WindowSpec(1024, 256, 20))
    s.append(0, np.ones((1024, 3)))
    picks = s.accept(probabilities(1024, (0, 100, 0.9)))
    w = module.StreamingWorker()
    entry = {
        "station": {"id": "XX.ONE."},
        "buffer": s,
        "contract": {"diff": True, "sampling_mode": "resample"},
    }

    @contextmanager
    def failing_transaction(**kwargs):
        with connect(**kwargs) as con:
            yield con
            raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(module, "connect", failing_transaction)
    with pytest.raises(RuntimeError, match="commit failure"):
        w.commit([entry], [picks])
    assert not rows("SELECT * FROM realtime_picks")
    from backend.edge.checkpoints import read

    assert read("XX.ONE.") is None


def test_association_process_restores_native_checkpoint_without_inference(
    isolated, monkeypatch
):
    from dataclasses import asdict
    from backend.db import connect, state, now
    from backend.config import settings
    from backend.algorithm_contract import MODEL_SHA256
    from backend.runtime_settings import RuntimeConfig
    from backend.edge.stream_association import load_active

    spec = WindowSpec(sample_rate=40, time_offset=0.007)
    s = SlidingStation(spec)
    s.append(100000, np.ones((10240, 3)))
    s.accept(probabilities(10240, (0, 9000, 0.8)))
    config = RuntimeConfig().model_dump()
    config["picking"]["sampling_mode"] = "native"
    contract = {
        **asdict(spec),
        "diff": True,
        "sampling_mode": "native",
        "model": MODEL_SHA256,
        "version": 2,
    }
    with connect() as con:
        con.execute(
            "INSERT INTO stations(id,network,station,latitude,longitude,enabled,last_sample,updated_at) VALUES (?,?,?,?,?,1,?,?)",
            ("XX.ONE.", "XX", "ONE", 30, 105, now(), now()),
        )
    state(
        f"picking:v1:{settings.node_id}:XX.ONE.",
        {"contract": contract, "checkpoint": s.checkpoint()},
    )
    active = load_active({"config": config})
    assert len(active) == 1
    assert active[0]["buffer"].spec.sample_rate == 40
    assert active[0]["buffer"].watermark == s.watermark
    assert not hasattr(active[0]["buffer"], "buffer")  # metadata only, no probability/ring copy


def test_native_retention_survives_independent_storage_process(isolated, monkeypatch):
    from backend.config import settings
    from backend.storage_policy import publish, picker_history, StoragePolicy
    from backend.runtime_settings import RuntimeConfig

    monkeypatch.setattr(settings, "edge_enabled", True)
    monkeypatch.setattr(settings, "inference_backend", "cpu")
    config = RuntimeConfig().model_dump()
    config["picking"]["sampling_mode"] = "native"
    publish(config["storage"], 10, configuration=config)
    # Storage process still has its initial env and never imports the central DB config.
    monkeypatch.setattr(settings, "pick_sampling_mode", "resample")
    assert picker_history() > 4 * 10240
    publish(StoragePolicy().model_dump(), 10)  # old consumer cannot lower the guard
    assert picker_history() > 4 * 10240
    config["picking"]["sampling_mode"] = "resample"
    publish(config["storage"], 9, configuration=config)
    assert picker_history() > 4 * 10240
    publish(config["storage"], 11, configuration=config)
    assert picker_history() < 2000


def test_subsample_component_clock_alignment_is_only_allowed_when_resampling(
    isolated, monkeypatch
):
    from obspy import read
    from backend.edge.stream_input import read_samples

    station, stamp = write_stream(isolated, monkeypatch, offset=0)
    path = isolated / "waves.mseed"
    stream = read(path)
    stream[1].stats.starttime += 0.005  # fraction of a 40 Hz sample
    stream[1].data = np.ma.array(stream[1].data, mask=False)
    stream[1].data.mask[1600:2000] = True
    stream.split().write(str(path), format="MSEED")
    start = round((stamp + 25) * 40)
    with pytest.raises(ValueError, match="禁止插值"):
        read_samples(station, start, start + 1600, 40, native=True)
    actual, data = read_samples(station, start, start + 1600, 40)
    assert actual == start and 500 < len(data) < 601
    assert np.isfinite(data).all()  # stops at the first actual gap


def test_microsecond_header_rounding_does_not_create_artificial_sample_gaps(
    isolated, monkeypatch
):
    from obspy import read
    from backend.edge.stream_input import read_samples

    station, stamp = write_stream(isolated, monkeypatch, rate=200, offset=0)
    path = isolated / "waves.mseed"
    stream = read(path)
    stream[1].stats.starttime += 0.000001
    stream.write(str(path), format="MSEED")
    start = round((stamp + 3) * 100)
    for offset in range(0, 3072, 1024):
        actual, data = read_samples(station, start + offset, start + offset + 1024, 100)
        assert actual == start + offset
        assert data.shape == (1024, 3)
