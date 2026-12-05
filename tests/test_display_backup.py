import asyncio
from datetime import datetime, timezone
import json
import sys
import time

import httpx
import pytest

from backend.dashboard import Dashboard
from backend.broadcast_context import card_prose
from backend import event_literature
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


def test_literature_shares_one_hour_cache_and_keeps_previous_results(monkeypatch):
    monkeypatch.setattr(
        event_literature.settings, "literature_base_url", "https://literature.test"
    )
    create_client = httpx.AsyncClient
    requests = 0

    def respond(request):
        nonlocal requests
        requests += 1
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "document_id": "paper-1",
                        "title": "四川断裂构造",
                        "authors": "作者甲、作者乙、作者丙",
                        "matches": [
                            {
                                "kind": "text",
                                "snippet_markdown": "四川龙门山断裂位于青藏高原东缘。",
                            }
                        ],
                    }
                ]
            },
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: create_client(
            transport=httpx.MockTransport(respond), **kwargs
        ),
    )

    async def exercise():
        cache = event_literature.EventLiterature()
        first, second = await asyncio.gather(
            cache.for_area("四川"), cache.for_area("四川")
        )
        assert first == second and first["status"] == "ready" and requests == 1
        key = next(iter(cache.cache))
        expires_at, _ = cache.cache[key]
        assert 3598 < expires_at - time.monotonic() <= 3600
        cache.cache[key] = (time.monotonic() - 1, first)
        assert await cache.for_area("四川") == first
        assert await cache.for_area("四川") == first
        await asyncio.gather(*cache.pending.values())
        assert requests == 2
        await cache.close()

    asyncio.run(exercise())
