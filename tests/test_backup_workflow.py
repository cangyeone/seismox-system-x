"""A failed encrypted write must not authorize source retention cleanup."""

import json
from types import SimpleNamespace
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
        if args[0] == "/usr/bin/ssh":
            return SimpleNamespace(stdout="20261004T114406Z\n")
        if "backup" in args:
            raise subprocess.CalledProcessError(1, args)
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(offsite, "run", command)
    with pytest.raises(subprocess.CalledProcessError):
        offsite.synchronize(tmp_path)
    transfer = next(c for c in calls if c[0] == "/usr/bin/rsync")
    assert "mini:/Users/yuziye/SeismicX/infra/wal/" in transfer
    assert not any("/infra/snapshots/" in part for c in calls for part in c)
    assert not any("receipt --snapshot" in part for c in calls for part in c)
    assert not any("forget" in c for c in calls)
    assert not (tmp_path / "status.json").exists()
