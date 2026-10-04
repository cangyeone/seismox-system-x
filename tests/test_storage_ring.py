import os
import time
from types import SimpleNamespace
import numpy as np
import pytest
from obspy import Stream, Trace
from backend.config import settings
from backend import capture_store
from backend.storage_policy import StoragePolicy, publish, read
from backend import waveform_archive as archive
from backend.waveform_storage import _storage_guard

GIB = 1024**3


@pytest.fixture
def disk(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path / "runtime")
    monkeypatch.setattr(settings, "database_url", "")
    monkeypatch.setattr(settings, "capture_spool", True)
    monkeypatch.setattr(settings, "node_id", "test-node")
    settings.data_dir.mkdir()
    capture_store.init_db()
    monkeypatch.setattr(
        "backend.waveform_storage.shutil.disk_usage",
        lambda p: SimpleNamespace(free=20 * GIB),
    )
    mount = tmp_path / "disk"
    mount.mkdir()

    def check(p):
        if not p.exists():
            raise OSError("disk unplugged")

    monkeypatch.setattr(archive, "volume_check", check)
    monkeypatch.setattr(archive, "_free", lambda fd: 20 * GIB)
    return mount


def wave(name, age=7200):
    folder = settings.data_dir / "waveforms"
    folder.mkdir(exist_ok=True)
    path = folder / (name + ".mseed")
    stream = Stream(
        [
            Trace(
                np.arange(100, dtype=np.int32),
                header={
                    "network": "XX",
                    "station": name,
                    "channel": "BHZ",
                    "sampling_rate": 20,
                },
            )
        ]
    )
    stream.write(str(path), format="MSEED")
    os.utime(path, (time.time() - age, time.time() - age))
    with capture_store.connect() as con:
        con.execute(
            "INSERT INTO archive_offsets VALUES (?,?)", (str(path), path.stat().st_size)
        )
        con.execute(
            "INSERT INTO waveform_files VALUES (?,?,?,?,?,?)",
            (
                str(path),
                "XX." + name + ".",
                "1970-01-01",
                "1970-01-02",
                "test",
                "1970-01-01",
            ),
        )
    return path


def configure(disk, **values):
    policy = StoragePolicy(external_enabled=True, external_mount=str(disk), **values)
    publish(policy.model_dump(), 1)
    return policy


def test_capacity_ring_deletes_oldest_but_protects_live_and_pinned(disk):
    older = wave("OLD", 9000)
    newer = wave("NEW", 8000)
    live = wave("LIVE", 10)
    from backend.events import emit

    with capture_store.connect() as con:
        emit(
            con,
            "seismicx.waveform.ready",
            {
                "segments": {
                    str(newer): {"offset": 0, "length": 4096, "sha256": "test"}
                },
                "indexes": [],
            },
            "protected",
        )
    publish(
        StoragePolicy(local_retention_hours=0, local_max_gb=9000 / GIB).model_dump(), 1
    )
    report = _storage_guard()
    assert not older.exists() and newer.exists() and live.exists()
    assert report["used_bytes"] == 8192 and report["pinned_files"] == 1
    assert report["deleted_files"] == 1


def test_time_ring_does_not_touch_event_objects_or_unrelated_paths(disk):
    old = wave("OLD", 8000)
    recent = wave("RECENT", 100)
    evidence = settings.data_dir / "objects"
    evidence.mkdir()
    (evidence / "event.mseed").write_bytes(b"immutable")
    (settings.data_dir / "waveforms/foreign.txt").write_text("user data")
    publish(StoragePolicy(local_retention_hours=1, local_max_gb=0).model_dump(), 1)
    _storage_guard()
    assert not old.exists() and recent.exists()
    assert (evidence / "event.mseed").read_bytes() == b"immutable"
    assert (settings.data_dir / "waveforms/foreign.txt").read_text() == "user data"


def test_policy_rejects_unbounded_local_buffer_and_stale_revision(disk):
    with pytest.raises(ValueError):
        StoragePolicy(local_retention_hours=0, local_max_gb=0)
    with pytest.raises(ValueError):
        StoragePolicy(external_enabled=True, external_mount="/")
    with pytest.raises(ValueError):
        StoragePolicy(local_warning_gb=1)
    a = StoragePolicy(local_retention_hours=10)
    publish(a.model_dump(), 3)
    publish(StoragePolicy(local_retention_hours=20).model_dump(), 2)
    assert read().local_retention_hours == 10


def test_external_ring_retains_no_age_limit_and_does_not_recopy_evicted(disk):
    first = wave("FIRST", 100000)
    second = wave("SECOND", 8000)
    configure(disk, external_max_gb=5000 / GIB)
    result = archive.cycle()
    assert result["error"] is None
    assert result["copied_files"] == 2 and result["evicted_files"] == 1
    assert archive.receipt(first)["status"] == "evicted"
    assert archive.receipt(second)["status"] == "ready"
    assert archive.cycle()["copied_files"] == 0
    assert archive.read_archived(second) == second.read_bytes()
    with pytest.raises(FileNotFoundError):
        archive.read_archived(first)


def test_pause_unplug_and_replacement_preserves_old_disk_and_resumes(disk):
    first = wave("FIRST", 100000)
    second = wave("SECOND", 8000)
    configure(disk, external_max_gb=5000 / GIB, external_full_mode="pause")
    result = archive.cycle()
    assert result["state"] == "waiting"
    original = archive.receipt(first)
    assert original and not archive.receipt(second)
    old_disk = disk.with_name("old-disk")
    disk.rename(old_disk)
    assert archive.cycle()["state"] == "waiting" and not disk.exists()
    # Simulate mounting the replacement at the configured path.
    disk.mkdir()
    result = archive.cycle()
    assert result["error"] is None and result["copied_files"] == 1
    assert archive.receipt(second)["volume"] != original["volume"]
    assert (old_disk / "SeismicX-waveforms/test-node" / original["name"]).exists()
    with pytest.raises(FileNotFoundError):
        archive.read_archived(first)


def test_archived_waveforms_remain_readable_after_local_rotation(disk):
    path = wave("TEST")
    configure(disk, local_retention_hours=1)
    assert archive.cycle()["copied_files"] == 1
    report = _storage_guard()
    assert report["deleted_files"] == 1 and not path.exists()
    assert capture_store.rows("SELECT * FROM waveform_files WHERE path=?", (str(path),))
    from backend.storage_refs import read_waveform

    stream = read_waveform(str(path))
    assert stream[0].stats.npts == 100
    item = archive.receipt(path)
    target = disk / "SeismicX-waveforms/test-node" / item["name"]
    target.write_bytes(b"bad")
    with pytest.raises(ValueError, match="checksum"):
        read_waveform(str(path))


def test_external_failure_does_not_block_local_ring_but_records_expiry(disk):
    path = wave("OLD")
    configure(disk, local_retention_hours=1)
    disk.rmdir()
    assert archive.cycle()["state"] == "waiting"
    result = _storage_guard()
    assert not path.exists() and result["error"] is None
    assert result["unarchived_expired_files"] == 1


def test_capacity_cannot_force_removal_of_recent_waveforms(disk):
    path = wave("LIVE", 10)
    publish(
        StoragePolicy(local_retention_hours=0, local_max_gb=100 / GIB).model_dump(), 1
    )
    with pytest.raises(RuntimeError, match="保护数据"):
        _storage_guard()
    assert path.exists()


def test_archive_checksum_and_no_receipt_after_copy_failure(disk, monkeypatch):
    path = wave("TEST")
    configure(disk)
    original = archive._atomic_write
    monkeypatch.setattr(
        archive,
        "_atomic_write",
        lambda *a: (_ for _ in ()).throw(OSError("disk removed")),
    )
    assert archive.cycle()["error"] and not archive.receipt(path)
    monkeypatch.setattr(archive, "_atomic_write", original)
    assert archive.cycle()["copied_files"] == 1
    assert archive.read_archived(path) == path.read_bytes()


def test_real_mount_guard_rejects_plain_directory(tmp_path):
    from backend.waveform_archive import volume_check

    with pytest.raises(OSError, match="未挂载"):
        volume_check(tmp_path)
    assert not (tmp_path / "SeismicX-waveforms").exists()


def test_eviction_crash_finishes_metadata_cleanup(disk):
    path = wave("FIRST")
    configure(disk)
    assert archive.cycle()["copied_files"] == 1
    item = archive.receipt(path)
    with archive.ledger() as con:
        con.execute("UPDATE files SET status='evicted' WHERE path=?", (str(path),))
    target = disk / "SeismicX-waveforms/test-node" / item["name"]
    target.unlink()  # Crash after deleting the waveform, before deleting its sidecar.
    result = archive.cycle()
    assert result["error"] is None and result["copied_files"] == 0
    assert not target.with_suffix(".json").exists()


def test_old_client_config_save_preserves_existing_storage_policy(disk):
    from backend import db
    from backend.runtime_settings import snapshot, save, UpdateConfig

    db.init_db()
    current = snapshot()
    current["config"]["storage"]["local_retention_hours"] = 123
    saved = save(UpdateConfig(revision=0, config=current["config"]), "test")
    legacy = dict(saved["config"])
    legacy.pop("storage")
    saved = save(UpdateConfig(revision=saved["revision"], config=legacy), "test")
    assert saved["config"]["storage"]["local_retention_hours"] == 123
