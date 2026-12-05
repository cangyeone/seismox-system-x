"""A failed encrypted write must not authorize source retention cleanup."""

import json
import subprocess
import pytest
from deploy.infra import offsite


def test_incremental_wal_failure_does_not_send_receipt_or_repull_waveforms(
    tmp_path, monkeypatch
):
    (tmp_path / "repository").mkdir()
    (tmp_path / "repository/config").write_text("test")
    (tmp_path / "full-status.json").write_text(
        json.dumps({"snapshot": "20261004T114406Z"})
    )
    calls = []

    def command(args, **kwargs):
        args = list(map(str, args))
        calls.append(args)
        if "backup" in args:
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(args, 0, stdout="")

    def transfer_while_healthy(args, probe, **kwargs):
        probe()
        return command(args, **kwargs)

    monkeypatch.setattr(offsite, "full_window", lambda **kwargs: False)
    monkeypatch.setattr(offsite.subprocess, "run", command)
    monkeypatch.setattr(offsite, "guarded_run", transfer_while_healthy)
    monkeypatch.setattr(offsite, "run", command)
    with pytest.raises(subprocess.CalledProcessError):
        offsite.synchronize(tmp_path)
    transfer = next(c for c in calls if c[0] == "/usr/bin/rsync")
    assert "mini:/Users/yuziye/SeismicX/infra/wal/" in transfer
    assert not any("/infra/snapshots/" in part for c in calls for part in c)
    assert not any("receipt --snapshot" in part for c in calls for part in c)
    assert not any("forget" in c for c in calls)
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["ok"] is False
    assert status["error"] == "CalledProcessError"
    assert "last_success" not in status
    assert (tmp_path / "status.json").stat().st_mode & 0o777 == 0o600


def test_ssh_failure_preserves_last_success_without_reporting_success(tmp_path, monkeypatch):
    (tmp_path / "repository").mkdir()
    (tmp_path / "repository/config").write_text("test")
    previous = {"ok": True, "last_success": 123, "snapshot": "previous"}
    (tmp_path / "status.json").write_text(json.dumps(previous))

    def unavailable(args, **kwargs):
        raise subprocess.CalledProcessError(255, ["ssh", "private-command"])

    monkeypatch.setattr(offsite.subprocess, "run", unavailable)
    with pytest.raises(subprocess.CalledProcessError):
        offsite.synchronize(tmp_path)
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["last_success"] == 123
    assert status["snapshot"] == "previous"
    assert status["ok"] is False
    assert status["checked_at"] > 123
    assert "private-command" not in json.dumps(status)


def test_concurrent_backup_cannot_overwrite_owner_status(tmp_path):
    import fcntl

    previous = {"ok": True, "last_success": 123}
    (tmp_path / "status.json").write_text(json.dumps(previous))
    with (tmp_path / "backup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            offsite.synchronize(tmp_path)
    assert json.loads((tmp_path / "status.json").read_text()) == previous
