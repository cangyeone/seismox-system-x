import asyncio
import json
from datetime import datetime, timedelta, timezone
import pytest
from fastapi.testclient import TestClient
from backend.config import settings
from backend.db import init_db, connect, rows, state, now
from backend.broadcast_feeds import (
    cenc_record,
    observe_events,
    feed,
    sync_cenc,
    same_event,
)
from backend.broadcast_context import messages_for, decode_brief
from backend.broadcast import BroadcastService, fingerprint, cached
from backend.app import app


@pytest.fixture
def database(tmp_path, monkeypatch):
    for key, value in settings.model_dump().items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "auto_sync", False)
    monkeypatch.setattr(settings, "api_token", "")
    monkeypatch.setattr(settings, "broadcast_relay_url", "")
    init_db()


def insert(eid="usgs:one", source="USGS", seconds=0, lon=110):
    event = {
        "id": eid,
        "origin_time": (datetime.now(timezone.utc) - timedelta(seconds=seconds))
        .isoformat()
        .replace("+00:00", "Z"),
        "latitude": 30,
        "longitude": lon,
        "depth_km": 10,
        "magnitude": 4.5,
        "magnitude_type": "M",
        "place": "test event",
        "source": source,
        "status": "external",
        "updated_at": now(),
    }
    with connect() as db:
        db.execute(
            f"INSERT INTO events({','.join(event)}) VALUES ({','.join('?' for _ in event)})",
            list(event.values()),
        )
    return event


def test_cenc_beijing_time_and_manual_review_preserved(database, monkeypatch):
    record = {
        "id": "CD.1",
        "time": "2026-10-02 03:04:05",
        "latitude": 38.5,
        "longitude": 114.2,
        "depth": 8,
        "magnitude": 2,
        "location": "河北",
    }
    assert cenc_record(record)["origin_time"] == "2026-10-01T19:04:05Z"

    class Response:
        def json(self):
            return [record, {"bad": True}]

    monkeypatch.setattr("backend.broadcast_feeds.get", lambda *a, **kw: Response())
    assert sync_cenc()["skipped"] == 1
    with connect() as db:
        db.execute(
            "UPDATE events SET magnitude=3,status='reviewed',version=2 WHERE id='cenc:CD.1'"
        )
    sync_cenc()
    assert rows("SELECT * FROM events")[0]["magnitude"] == 3
    with pytest.raises(ValueError):
        cenc_record({**record, "latitude": float("nan")})


def test_notices_baseline_restart_revisions_and_late_history(database):
    insert()
    observe_events(True)
    assert not feed(0)["notices"]
    insert("usgs:two", seconds=10, lon=140)
    observe_events()
    assert [x["id"] for x in feed(0)["notices"]] == ["usgs:two"]
    cursor = feed()["cursor"]
    with connect() as db:
        db.execute("UPDATE events SET magnitude=5,version=2 WHERE id='usgs:two'")
    observe_events(True)
    observe_events()
    insert("usgs:old", seconds=86400)
    insert("manual:recent", source="manual")
    observe_events()
    assert not feed(cursor)["notices"]
    assert len(feed(0)["notices"]) == 1
    # First ever China import is baseline, not hundreds of breaking reports.
    insert("cenc:first", source="CENC", lon=50)
    observe_events()
    assert len(feed(0)["notices"]) == 1
    insert("cenc:new", source="CENC", lon=60)
    observe_events()
    assert len(feed(cursor)["notices"]) == 1


def test_cross_source_dedup_keeps_original_catalog_and_handles_dateline(database):
    state("broadcast:source:USGS", True)
    state("broadcast:source:CENC", True)
    a = insert(lon=179.9)
    b = insert("cenc:same", "CENC", seconds=1, lon=-179.9)
    assert same_event(a, b)
    observe_events()
    assert len(feed(0)["notices"]) == 1
    assert len(feed()["events"]) == 1
    assert feed()["events"][0]["alternate_reports"][0]["source"] == "CENC"
    assert len(rows("SELECT * FROM events")) == 2


def test_grounded_model_budget_and_json_validation(database):
    e = insert()
    ctx = {
        "geology_region": "四川",
        "science_title": "P 波与 S 波",
        "web_evidence": {"geology": ["文" * 10000], "science": ["P波比S波快"]},
    }
    msgs, bound, output = messages_for(e, ctx)
    assert bound + output < 8000
    assert "网页文字" in msgs[0]["content"]
    assert (
        decode_brief(
            '```json\n{"analysis":"已知事实","geology":"区域背景","science":"科普"}\n```'
        )["analysis"]
        == "已知事实"
    )
    with pytest.raises(ValueError):
        decode_brief("只有一段不完整的回答")
    with pytest.raises(ValueError):
        decode_brief('{"analysis":"", "geology":"", "science":""}')
    revised = {**e, "magnitude": 5}
    assert fingerprint(e) != fingerprint(revised)


def test_science_does_not_publish_invented_magnitude_energy_ratios():
    from backend.broadcast_context import ground_science

    context = {"web_evidence": {"science": ["震级采用对数刻度，不能直接推断实际震感。"]}}
    prose = {"analysis": "震情", "geology": "地质", "science": "3.3级地震的能量是10级地震的1/10000。"}
    guarded = ground_science(prose, context)
    assert guarded["science"] == ""
    assert guarded["science_generation"] == "unavailable"
    assert guarded["analysis"] == prose["analysis"]
    source = {"web_evidence": {"science": ["每增加1级，振幅约增加10倍。"]}}
    grounded = {**prose, "science": "震级增加1级时，振幅约为10倍。"}
    assert ground_science(grounded, source)["science_generation"] == "model"


def test_bounded_queues_auth_and_real_async_worker(database, monkeypatch):
    monkeypatch.setattr(settings, "broadcast_llm_provider", "local")
    event = insert()

    async def research(e):
        return {
            "geology_region": "test event",
            "science_title": "P 波与 S 波",
            "web_evidence": {},
            "sources": [],
        }

    async def complete(*args):
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "analysis": "事实",
                                "geology": "未知",
                                "science": "波速不同",
                            }
                        )
                    }
                }
            ]
        }, "test-local"

    monkeypatch.setattr("backend.brief_search.research_deepseek", research)
    monkeypatch.setattr("backend.analysis.complete", complete)
    monkeypatch.setattr(
        "backend.event_waves.wave_bundle",
        lambda e: {"status": "unavailable", "waves": [], "errors": ["no real data"]},
    )
    with TestClient(app) as client:
        client.portal.call(app.state.broadcast.start)
        assert client.get("/api/broadcast/events/missing/brief").status_code == 404
        assert (
            client.get("/api/broadcast/events/usgs:one/brief").json()["status"]
            == "idle"
        )
        client.post("/api/broadcast/events/usgs:one/brief")
        client.post("/api/broadcast/events/usgs:one/waves")
        import time

        until = time.time() + 3
        while time.time() < until:
            result = client.get("/api/broadcast/events/usgs:one/brief").json()
            wave = client.get("/api/broadcast/events/usgs:one/waves").json()
            if result["status"] == "ready" and wave["status"] == "unavailable":
                break
            time.sleep(0.02)
        assert result["status"] == "ready" and result["provider"] == "local"
        assert wave["waves"] == []
        monkeypatch.setattr(settings, "api_token", "private-test")
        assert client.get("/api/broadcast/feed").status_code == 200
        assert client.post("/api/broadcast/events/usgs:one/brief").status_code == 200

        client.portal.call(app.state.broadcast.stop)

    async def queues():
        service = BroadcastService()
        for i in range(8):
            await service.brief({**event, "id": str(i)}, True)
        assert (await service.brief({**event, "id": "overflow"}, True))[
            "status"
        ] == "deferred"
        assert service.ai_queue.qsize() == 8

    asyncio.run(queues())


def test_deepseek_broadcast_searches_each_card_and_caches_the_pro_summary(database, monkeypatch):
    import httpx
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "broadcast_llm_provider", "cloud")
    monkeypatch.setattr(settings, "cloud_llm_base_url", "https://api.deepseek.com")
    monkeypatch.setattr(settings, "cloud_llm_model", "deepseek-v4-flash")
    monkeypatch.setattr(settings, "deepseek_api_key", SecretStr("test-deepseek-key"))
    monkeypatch.setattr(settings, "literature_base_url", "https://literature.test")
    event = insert("usgs:us7000demo")
    requests = []

    def respond(request):
        assert request.url.host == "api.deepseek.com"
        method = request.url.path
        data = json.loads(request.content)
        requests.append((method, data))
        assert request.headers["authorization"] == "Bearer test-deepseek-key"
        if method == "/v1/tools/search":
            query = data["query"]
            if "us7000demo" in query:
                url = "https://earthquake.usgs.gov/earthquakes/eventpage/us7000demo"
                snippet = "USGS bulletin for this event."
            elif "tectonic setting" in query:
                url = "https://www.usgs.gov/regional-geology"
                snippet = "Mapped tectonic faults in the test event region."
            else:
                url = "https://www.usgs.gov/earthquake-science"
                snippet = "Earthquake science from the USGS."
            return httpx.Response(200, json={"results": [
                {"url": "javascript:alert(1)", "snippet": "Rejected URL"},
                {"url": "https://www.usgs.gov/other-region", "snippet": "Unrelated tectonic setting", "rerank_score": 3},
                {"url": url, "snippet": snippet, "title": snippet, "rerank_score": 2.0},
            ]})
        assert data["model"] == "deepseek-v4-flash"
        assert data["response_format"] == {"type": "json_object"}
        prompt = json.loads(data["messages"][1]["content"])
        assert "literature" not in prompt
        assert set(prompt["web_evidence"]) == {"event", "geology", "science"}
        return httpx.Response(200, json={
            "model": "deepseek-v4-flash",
            "choices": [{"message": {"content": json.dumps({
                "analysis": "已知震情",
                "geology": "test event 地区的构造背景",
                "science": "指定主题的科普内容",
            })}}],
        })

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kw: factory(transport=httpx.MockTransport(respond), **kw),
    )

    async def run():
        service = BroadcastService()
        service.start()
        try:
            assert (await service.brief(event, True))["status"] == "queued"
            await asyncio.wait_for(service.ai_queue.join(), 4)
            result = await service.brief(event, True)
            assert result["status"] == "ready"
            assert result["provider"] == "deepseek" and result["model"] == "deepseek-v4-flash"
            assert {source["kind"] for source in result["context"]["sources"]} == {
                "event", "geology", "science",
            }
            assert result["context"]["search_provider"] == "deepseek"
            assert result["geology"].startswith("test event")
            assert all(not source["url"].endswith("/other-region") for source in result["context"]["sources"]
                       if source["kind"] == "geology")
            assert "web_evidence" not in result["context"]
            assert service.ai_queue.qsize() == 0
        finally:
            await service.stop()

    asyncio.run(run())
    assert [path for path, _ in requests].count("/v1/tools/search") == 3
    assert requests[-1][0] == "/chat/completions"


def test_geology_evidence_requires_region_and_tectonics_in_same_excerpt():
    from backend.brief_search import _geology_passage, geology_matches_region

    broad = {"snippet": "Timor-Leste is vulnerable to flooding. New Guinea has active tectonic faults."}
    relevant = {"summary": "Recent studies document active tectonic faults around Timor-Leste."}
    assert not _geology_passage(broad, "Timor Leste")
    assert _geology_passage(relevant, "Timor Leste")
    assert not geology_matches_region("New Guinea arc, southeast of Timor-Leste", "Timor Leste")
    assert geology_matches_region("Timor-Leste 周边的构造背景", "Timor Leste")


def test_concurrent_metadata_transactions_do_not_deadlock(database):
    from concurrent.futures import ThreadPoolExecutor

    def write(i):
        state("concurrent:" + str(i), {"value": i})
        return state("concurrent:" + str(i))["value"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(write, i) for i in range(96)]
        assert [f.result(timeout=5) for f in futures] == list(range(96))


def test_science_topics_are_distinct_persistent_and_bounded(database):
    from backend.broadcast_context import science_for, SCIENCE

    events = [{"id": f"topic:{i}"} for i in range(12)]
    topics = [science_for(e)[0] for e in events]
    assert len(set(topics)) == len(SCIENCE) == 12
    assert [science_for(e)[0] for e in reversed(events)] == list(reversed(topics))
    # Revising a magnitude keeps the selected educational topic.
    assert science_for({**events[0], "magnitude": 7})[0] == topics[0]
    for i in range(12, 215):
        science_for({"id": f"topic:{i}"})
    with connect() as db:
        stored = json.loads(
            db.execute(
                "SELECT value FROM state WHERE key='broadcast:science-topics:v2'"
            ).fetchone()[0]
        )
    assert len(stored) == 200
    assert len({item[1] for item in stored[-12:]}) == 12


def test_science_requires_its_own_web_evidence(database, monkeypatch):
    from backend.broadcast_context import ground_science
    from backend.brief_search import research_deepseek
    from pydantic import SecretStr

    event = insert()
    monkeypatch.setattr(settings, "deepseek_api_key", SecretStr("test-search-only"))

    async def lookup(client, event, kind, query, region):
        if kind == "geology":
            return [{
                "title": "Regional tectonics",
                "kind": "geology",
                "url": "https://www.usgs.gov/test-regional",
                "text": "Mapped regional faults",
            }]
        return []

    monkeypatch.setattr("backend.brief_search._lookup", lookup)
    context = asyncio.run(research_deepseek(event))
    assert context["search_provider"] == "deepseek"
    assert not any(source["kind"] == "science" for source in context["sources"])
    assert ground_science({"science": "模型自行生成的科普。"}, context)["science"] == ""
    assert any(source["kind"] == "geology" for source in context["sources"])


def test_broadcast_model_switch_separates_cache_and_skips_obsolete_queue(
    database, monkeypatch
):
    from backend.broadcast import model_profile, brief_key, save
    from backend.runtime_settings import (
        RuntimeConfig,
        UpdateConfig,
        save as save_settings,
    )

    event = insert()
    config = RuntimeConfig()
    config.system.broadcast_llm_provider = "local"
    config.system.cloud_llm_base_url = "https://model.example/v1"
    config.system.cloud_llm_model = "cloud-test"
    save_settings(UpdateConfig(revision=0, config=config), "test-admin")
    local_key = brief_key(event, model_profile())
    save(
        local_key, {"status": "ready", "provider": "local", "analysis": "local cached"}
    )
    calls = []

    async def research(e):
        return {
            "geology_region": "test event",
            "web_evidence": {},
            "science_title": "P 波与 S 波",
            "sources": [],
        }

    async def complete(messages, output, provider):
        calls.append(provider)
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "analysis": "online facts",
                                "geology": "regional facts",
                                "science": "P wave facts",
                            }
                        )
                    }
                }
            ]
        }, "cloud-test"

    monkeypatch.setattr("backend.brief_search.research_deepseek", research)
    monkeypatch.setattr("backend.analysis.complete", complete)

    async def run():
        service = BroadcastService()
        assert (await service.brief(event))["analysis"] == "local cached"
        await service.brief({**event, "id": "obsolete-local"}, True)
        config.system.broadcast_llm_provider = "cloud"
        save_settings(UpdateConfig(revision=1, config=config), "test-admin")
        assert brief_key(event, model_profile()) != local_key
        assert (await service.brief(event))["status"] == "idle"
        service.start()
        await service.brief(event, True)
        await asyncio.wait_for(service.ai_queue.join(), 3)
        result = await service.brief(event)
        assert result["provider"] == "cloud" and result["model"] == "cloud-test"
        assert result["total_budget"] < 8000
        assert calls == ["cloud"]
        assert cached(local_key)["analysis"] == "local cached"
        assert "endpoint" not in result and "api_key" not in json.dumps(result)
        await service.stop()

    asyncio.run(run())


def test_public_notices_and_playlist_include_later_events_and_parameter_revisions(
    database,
):
    a = insert()
    observe_events(True)
    initial = feed()
    b = insert("usgs:later", seconds=-1, lon=140)
    observe_events()
    updated = feed(initial["cursor"])
    assert updated["events"][0]["id"] == b["id"]
    assert updated["notices"][0]["id"] == b["id"]
    with connect() as db:
        db.execute("UPDATE events SET magnitude=5.2,version=2 WHERE id=?", (b["id"],))
    observe_events()
    revised = feed(updated["cursor"])
    assert revised["events"][0]["magnitude"] == 5.2
    assert not revised["notices"]
