import asyncio
from datetime import datetime, timezone
import json
import sys

import httpx
import pytest

from backend.dashboard import Dashboard
from backend.broadcast_context import card_prose
from deploy.infra.backup_window import BackupDeferred, full_window, guarded_run
from deploy.infra.backup import require_enabled


def test_dashboard_retains_last_public_data_when_catalog_stalls():
    async def exercise():
        code = 200

        def respond(request):
            assert request.headers["cookie"] == ""
            return httpx.Response(code, json={"stations": 10})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            cache = Dashboard(client, "http://api.test")
            await cache.fetch("overview", "/api/overview")
            before = cache.snapshot()["updated_at"]["overview"]
            code = 503
            await cache.fetch("overview", "/api/overview")
            assert cache.snapshot()["overview"] == {"stations": 10}
            assert cache.snapshot()["updated_at"]["overview"] == before
            assert "overview" in cache.snapshot()["delayed"]
            code = 200
            await cache.fetch("overview", "/api/overview")
            assert "overview" not in cache.snapshot()["delayed"]

    asyncio.run(exercise())


def test_full_backup_uses_shanghai_time_and_stops_when_live_probe_is_slow():
    assert not full_window(datetime(2026, 12, 5, 17, 59, tzinfo=timezone.utc))
    assert full_window(datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc))
    assert not full_window(
        datetime(2026, 12, 5, 20, 50, tzinfo=timezone.utc), minimum_minutes=15
    )
    assert not full_window(datetime(2026, 12, 5, 21, 0, tzinfo=timezone.utc))
    checks = 0

    def probe():
        nonlocal checks
        checks += 1
        if checks > 1:
            raise BackupDeferred("postgres_io_wait")

    with pytest.raises(BackupDeferred, match="postgres_io_wait"):
        guarded_run(
            [sys.executable, "-c", "import time; time.sleep(15)"],
            probe,
            timeout=4,
            interval=0.05,
        )


def test_card_drops_caution_sentence_and_keeps_geology():
    source = "龙门山位于青藏高原东缘。确认发震断层须结合震源机制等证据，现有资料不足，不能认定发震断层。"
    assert card_prose(source) == "龙门山位于青藏高原东缘。"


def test_backup_requires_an_explicit_admin_setting(tmp_path):
    with pytest.raises(BackupDeferred, match="disabled_by_admin"):
        require_enabled(tmp_path)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    policy = runtime / "storage-policy.json"
    policy.write_text(json.dumps({"policy": {"backup_enabled": True}}))
    require_enabled(tmp_path)
    policy.write_text(json.dumps({"policy": {"backup_enabled": False}}))
    with pytest.raises(BackupDeferred, match="disabled_by_admin"):
        require_enabled(tmp_path)
