"""Failure-oriented distributed streaming tests, reusable against PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from types import SimpleNamespace
import numpy as np
import pytest
from backend.config import settings
from backend.db import init_db, connect, one, rows
from backend.edge.leases import PartitionLeases, assignments, partition, fence
from backend.edge.sliding import SlidingStation, WindowSpec
from backend.edge.stream_worker import StreamingWorker
from backend.edge import checkpoints
from backend.job_leases import LeaseLost


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    for key, value in dict(
        data_dir=tmp_path,
        database_url="",
        node_id="test",
        stream_cluster_enabled=False,
        nats_url="",
        queue_backend="local",
        capture_spool=False,
    ).items():
        monkeypatch.setattr(settings, key, value)
    init_db()
    return tmp_path


def expire(owner):
    with connect() as con:
        con.execute(
            "UPDATE stream_nodes SET expires_at=0 WHERE owner=?", (owner.owner,)
        )
        con.execute(
            "UPDATE stream_leases SET expires_at=0 WHERE owner=?", (owner.session,)
        )


def ownership_invariants():
    a, b = PartitionLeases("picking", owner="a"), PartitionLeases("picking", owner="b")
    a.sync()
    b.sync()
    a.sync()
    b.sync()
    old = a.snapshot()
    assert old and b.snapshot() and not (old.keys() & b.snapshot().keys())
    assert len(old) + len(b.snapshot()) == a.count
    with pytest.raises(LeaseLost):
        PartitionLeases("picking", owner="a").sync()
    with connect() as con:
        fence(con, "picking", old)
    expire(a)
    b.sync()
    assert len(b.snapshot()) == a.count
    with connect() as con, pytest.raises(LeaseLost):
        fence(con, "picking", old)
    a.sync()
    b.sync()
    a.sync()
    # A recovered node can rejoin, but any former token has been replaced.
    assert all(a.snapshot().get(p) != t for p, t in old.items())
    a.close()
    b.close()


def test_ownership_rebalance_takeover_and_stale_fence(isolated):
    ownership_invariants()


def test_weighted_assignment_moves_only_new_nodes_shards():
    a = [{"owner": "a", "weight": 1}, {"owner": "b", "weight": 2}]
    old, new = (
        assignments(a, 1024),
        assignments(a + [{"owner": "c", "weight": 1}], 1024),
    )
    assert all(new[k] == "c" or new[k] == v for k, v in old.items())
    assert sum(v == "b" for v in old.values()) > sum(v == "a" for v in old.values())
    assert len({partition(f"XX.S{x}.", 256) for x in range(18000)}) == 256


def test_unsafe_shared_storage_and_topology_mismatch_rejected(isolated, monkeypatch):
    a = PartitionLeases("picking")
    a.sync()
    with pytest.raises(ValueError, match="拓扑"):
        PartitionLeases("picking", owner="b", count=64).sync()
    monkeypatch.setattr(settings, "stream_cluster_enabled", True)
    with pytest.raises(ValueError, match="PostgreSQL"):
        PartitionLeases("picking")
    a.close()


def takeover_checkpoint_invariants():
    from backend.algorithm_contract import MODEL_SHA256
    from backend.runtime_settings import Picking
    from test_streaming_picker import probabilities

    a = PartitionLeases("picking", owner="a")
    a.sync()
    sid = "XX.ONE."
    spec = WindowSpec(1024, 256, 20)
    contract = {
        **asdict(spec),
        "diff": True,
        "sampling_mode": "resample",
        "model": MODEL_SHA256,
        "version": 2,
    }
    s = SlidingStation(spec)
    s.append(0, np.ones((1024, 3)))
    fixed = s.accept(probabilities(1024, (0, 800, 0.6)))
    p = partition(sid, a.count)
    entry = {
        "station": {"id": sid},
        "buffer": s,
        "contract": contract,
        "partition": p,
        "lease": a.snapshot()[p],
    }
    StreamingWorker(a).commit([entry], [fixed])
    before = checkpoints.read(sid)
    expire(a)
    b = PartitionLeases("picking", owner="b")
    b.sync()
    with pytest.raises(LeaseLost):
        StreamingWorker(a).commit([entry], [[(0, 100, 0.99)]])
    assert checkpoints.read(sid) == before and not rows("SELECT * FROM realtime_picks")
    worker = StreamingWorker(b)
    restored = worker.station(
        {"id": sid},
        Picking(window_samples=1024, step_samples=256, min_gap_samples=20).model_dump(),
    )
    restored.update(partition=p, lease=b.snapshot()[p])
    buffer = restored["buffer"]
    assert buffer.next_start == 256 and buffer.provisional_count == 1
    for offset in (256, 512, 768):
        buffer.append(buffer.end, np.ones((1024 - len(buffer.buffer), 3)))
        picks = buffer.accept(probabilities(1024, (0, 802 - offset, 0.9)))
        worker.commit([restored], [picks])
    assert len(rows("SELECT * FROM realtime_picks")) == 1
    assert rows("SELECT score FROM realtime_picks")[0]["score"] == pytest.approx(0.9)
    assert checkpoints.read(sid)["checkpoint"]["next_start"] == 1024
    a.close()
    b.close()


def test_overlap_checkpoint_follows_station_to_another_node(isolated):
    takeover_checkpoint_invariants()


def test_concurrent_cluster_join_is_exclusive(isolated):
    workers = [PartitionLeases("picking", owner=f"node{i}") for i in range(4)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        for _ in range(3):
            list(pool.map(lambda w: w.sync(), workers))
    held = [p for w in workers for p in w.snapshot()]
    assert len(held) == len(set(held)) == 256
    for w in workers:
        w.close()


def test_hung_computation_cannot_renew_forever(isolated, monkeypatch):
    w = PartitionLeases("picking")
    w.sync()
    w.progress = -1e12
    monkeypatch.setattr(w.stop, "wait", lambda _: False)
    w._renew()
    assert not w.snapshot() and w.error == "processing-stalled"
    w.close()


def entries(stamp=600):
    return {
        f"XX.S{i}.": {
            "station": {"id": f"XX.S{i}.", "latitude": 30, "longitude": 105},
            "buffer": SimpleNamespace(spec=WindowSpec(), watermark=stamp * 100),
        }
        for i in range(4)
    }


def configuration():
    from backend.runtime_settings import RuntimeConfig

    cfg = {"revision": 0, "config": RuntimeConfig().model_dump()}
    cfg["config"]["system"].update(edge_interval_seconds=60, edge_window_seconds=180)
    return cfg


def test_time_slices_overlap_and_resume_without_clock_jump(isolated):
    from backend.edge.association_plan import plan, advance

    items = plan(entries(), configuration())
    assert len(items) == 1
    first = items[0]
    assert (first["start"], first["end"]) == (420, 600)
    with connect() as con:
        advance(con, first)
    assert plan(entries(), configuration()) == []
    subsequent = plan(entries(800), configuration())
    assert [i["end"] for i in subsequent] == [660, 720, 780]
    assert first["end"] - subsequent[0]["start"] == 120
    assert len({i["job_id"] for i in subsequent}) == 3
    with connect() as con, pytest.raises(ValueError, match="越过"):
        advance(con, subsequent[1])
    assert one("SELECT end_time FROM association_cursors")["end_time"] == 600


def test_failed_slice_backoff_does_not_block_other_regions(isolated, monkeypatch):
    from backend.edge.association_plan import plan, advance
    from backend.edge.stream_association import submit
    from backend.edge import realtime

    initial = plan(entries(), configuration())[0]
    with connect() as con:
        advance(con, initial)
    # Picks require waveform evidence. Failure must retain the old cursor and not
    # process later slices of the same group in this pass.
    with connect() as con:
        for i in range(10):
            con.execute(
                "INSERT INTO realtime_picks VALUES (?,?,?,?,?,?,?)",
                (
                    str(i),
                    f"XX.S{i % 4}.",
                    "Pg",
                    "1970-01-01T00:10:20.000000Z",
                    0.9,
                    "test",
                    "now",
                ),
            )
    calls = []

    def missing(*a):
        calls.append(a)
        raise OSError("storage down")

    monkeypatch.setattr(realtime, "cached_window", missing)
    jobs, errors = submit(list(entries(800).values()), configuration())
    assert not jobs and len(errors) == 1 and len(calls) == 1
    assert one("SELECT end_time FROM association_cursors")["end_time"] == 600
    assert plan(entries(800), configuration()) == []
    assert not rows("SELECT * FROM jobs")
    # A different region remains schedulable while the first retries.
    other = entries(800)
    for e in other.values():
        e["station"]["longitude"] = 20
    # A region identity includes its participating station IDs.
    other = {
        k + "NEW": {**e, "station": {**e["station"], "id": k + "NEW"}}
        for k, e in other.items()
    }
    assert plan(other, configuration())


def test_cursor_and_queue_transaction_rollback(isolated):
    from backend.edge.association_plan import plan, advance
    from backend.jobs import enqueue_in_transaction

    item = plan(entries(), configuration())[0]
    with pytest.raises(RuntimeError), connect() as con:
        advance(con, item)
        enqueue_in_transaction(con, "detect", {}, item["job_id"])
        raise RuntimeError("crash before commit")
    assert not rows("SELECT * FROM association_cursors") and not rows(
        "SELECT * FROM jobs"
    )


def test_cluster_status_has_no_internal_tokens_or_paths(isolated):
    from backend.edge.cluster_status import snapshot

    w = PartitionLeases("picking")
    w.sync()
    data = snapshot()
    encoded = json.dumps(data)
    assert data["domains"][0]["owned_partitions"] == 256
    assert w.session not in encoded and str(isolated) not in encoded
    assert all(t not in encoded for t in w.snapshot().values())
    w.close()


def test_legacy_migration_keeps_latest_overlap_and_is_repeatable(isolated):
    from backend.db import state
    from test_streaming_picker import probabilities

    spec = WindowSpec(1024, 256, 20, sample_rate=40, time_offset=0.007)
    buffer = SlidingStation(spec)
    buffer.append(0, np.ones((1024, 3)))
    buffer.accept(probabilities(1024, (0, 800, 0.7)))
    old = {
        "contract": asdict(spec),
        "checkpoint": buffer.checkpoint(),
        "updated_at": "2026-10-04",
    }
    state("picking:v1:old:XX.ONE.", old)
    buffer.append(buffer.end, np.ones((256, 3)))
    buffer.accept(probabilities(1024, (0, 802 - 256, 0.9)))
    latest = {
        "contract": asdict(spec),
        "checkpoint": buffer.checkpoint(),
        "updated_at": "2026-10-05",
    }
    state("picking:v1:new:XX.ONE.", latest)
    checkpoints.migrate()
    saved = checkpoints.read("XX.ONE.")
    assert saved["checkpoint"] == json.loads(json.dumps(latest["checkpoint"]))
    assert saved["checkpoint"]["next_start"] == 512
    assert one("SELECT watermark FROM stream_checkpoints")[
        "watermark"
    ] == pytest.approx(buffer.watermark / 40 + 0.007)
    # Re-running migration must never roll back a new-format writer's progress.
    with connect() as con:
        checkpoints.save(con, "XX.ONE.", asdict(spec), {"new": "progress"}, 99)
    checkpoints.migrate()
    assert checkpoints.read("XX.ONE.")["checkpoint"] == {"new": "progress"}


def test_node_capacity_rotates_all_assigned_stations(isolated, monkeypatch):
    from backend.edge import picker
    from backend.db import now

    monkeypatch.setattr(settings, "stream_station_capacity", 2)
    monkeypatch.setattr(settings, "edge_max_stations", 1)
    monkeypatch.setattr(picker, "skill_module", lambda: None)
    with connect() as con:
        for i in range(5):
            con.execute(
                "INSERT INTO stations(id,network,station,latitude,longitude,enabled,last_sample,updated_at) VALUES (?,?,?,?,?,1,?,?)",
                (f"XX.S{i}.", "XX", f"S{i}", 30, 105, now(), now()),
            )
    visited = []
    worker = StreamingWorker()
    monkeypatch.setattr(worker, "load", lambda s, *_: visited.append(s["id"]))
    for _ in range(3):
        result = worker.tick(configuration())
        assert result["assigned_stations"] == 5 and result["over_capacity"] == 3
    assert len(visited) == 6 and len(set(visited)) == 5
