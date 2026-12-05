from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from backend import accounts
from backend.api_roles import create_app
from backend.auth import bootstrap
from backend.config import settings
from backend.db import connect, init_db, now, one
from backend.http import zhihu_review

ORIGIN = "https://review.example"
PATH = zhihu_review.PREFIX
EVENT = "sx:review-test"


@pytest.fixture
def client(tmp_path, monkeypatch):
    for name, value in settings.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "database_url", "")
    monkeypatch.setattr(settings, "auto_sync", False)
    monkeypatch.setattr(settings, "zhihu_review_app_id", "1196")
    monkeypatch.setattr(settings, "zhihu_review_app_key", SecretStr("mock-app-key"))
    monkeypatch.setattr(
        settings, "zhihu_review_redirect_uri", ORIGIN + zhihu_review.CALLBACK
    )
    init_db()
    with connect() as db:
        db.execute(
            "INSERT INTO events(id,origin_time,latitude,longitude,depth_km,magnitude,source,status,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (EVENT, now(), 28.4, 108.1, 9, 4.4, "SeismicX", "candidate", now()),
        )
    with TestClient(
        create_app("review"), base_url=ORIGIN, headers={"Origin": ORIGIN}
    ) as client:
        yield client


def start(client):
    response = client.post(PATH + "/start", json={"event_id": EVENT})
    assert response.status_code == 200, response.text
    url = urlsplit(response.json()["authorization_url"])
    assert url.hostname == "openapi.zhihu.com"
    params = parse_qs(url.query)
    assert params["redirect_uri"] == [ORIGIN + zhihu_review.CALLBACK]
    assert "app_key" not in params
    return params["state"][0]


def test_oauth_confirms_one_candidate_version_without_admin_privileges(
    client, monkeypatch
):
    codes = []

    async def exchange(code):
        codes.append(code)
        return 80

    monkeypatch.setattr(zhihu_review, "exchange_code", exchange)
    confirm = f"{PATH}/events/{EVENT}/confirm"
    data = {"version": 1, "reason": "多台震相一致"}
    assert client.post(confirm, json=data).status_code == 401
    assert (
        client.post(
            PATH + "/start",
            headers={"Origin": "https://other.example"},
            json={"event_id": EVENT},
        ).status_code
        == 403
    )

    state = start(client)
    response = client.get(
        zhihu_review.CALLBACK,
        params={"authorization_code": "demo-code", "state": state},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert parse_qs(urlsplit(response.headers["location"]).query) == {
        "review_event": [EVENT]
    }
    assert (
        "HttpOnly" in response.headers["set-cookie"]
        and "Secure" in response.headers["set-cookie"]
    )
    assert "demo-code" not in response.headers["location"]
    assert client.get(PATH + "/session").json() == {
        "available": True,
        "authenticated": True,
    }
    assert client.get("/api/auth/session").json() == {"authenticated": False}
    assert client.get("/api/settings").status_code == 401
    assert client.patch(f"/api/events/{EVENT}", json={}).status_code == 401
    assert client.post(confirm, json={**data, "magnitude": 6}).status_code == 422
    assert (
        client.post(
            confirm, json=data, headers={"Origin": "https://other.example"}
        ).status_code
        == 403
    )
    assert client.post(confirm, json={**data, "version": 2}).status_code == 409
    assert client.post(confirm, json=data).json() == {
        "id": EVENT,
        "status": "reviewed",
        "version": 2,
    }
    assert client.post(confirm, json=data).status_code == 409
    row = one("SELECT status,version,magnitude FROM events WHERE id=?", (EVENT,))
    assert row == {"status": "reviewed", "version": 2, "magnitude": 4.4}
    assert (
        "多台震相一致"
        in one("SELECT reason FROM audit WHERE entity_id=?", (EVENT,))["reason"]
    )
    client.get(
        zhihu_review.CALLBACK,
        params={"authorization_code": "replay", "state": state},
        follow_redirects=False,
    )
    assert codes == ["demo-code"]
    assert client.post(PATH + "/logout").status_code == 200
    assert client.get(PATH + "/session").json()["authenticated"] is False


@pytest.mark.parametrize("state_mode", ["missing", "mismatch"])
def test_state_is_required_before_secret_exchange(client, monkeypatch, state_mode):
    async def unexpected(_):
        pytest.fail("Invalid callbacks must not exchange authorization codes")

    monkeypatch.setattr(zhihu_review, "exchange_code", unexpected)
    state = start(client)
    params = {"authorization_code": "untrusted-grant"}
    if state_mode == "mismatch":
        params["state"] = state + "x"
    response = client.get(zhihu_review.CALLBACK, params=params, follow_redirects=False)
    assert parse_qs(urlsplit(response.headers["location"]).query) == {
        "review_error": ["state"]
    }
    assert not client.get(PATH + "/session").json()["authenticated"]


def test_only_pinned_owner_can_log_in_or_use_existing_sessions(client, monkeypatch):
    owner = bootstrap("owner-user", "test-password")
    accounts.create("other-owner", "other-password", role="owner", actor_id=owner["id"])
    assert (
        client.post(
            "/api/auth/login",
            json={"username": "other-owner", "password": "other-password"},
        ).status_code
        == 200
    )
    monkeypatch.setattr(settings, "backoffice_owner_id", owner["id"])
    assert client.get("/api/settings").status_code == 401
    assert (
        client.post(
            "/api/auth/login",
            json={"username": "other-owner", "password": "other-password"},
        ).status_code
        == 401
    )
    response = client.post(
        "/api/auth/login", json={"username": "owner-user", "password": "test-password"}
    )
    assert response.status_code == 200 and response.json()["single_owner"]
    assert client.get("/api/settings").status_code == 200
    assert (
        client.post(
            "/api/auth/users",
            headers={"X-CSRF-Token": response.json()["csrf"]},
            json={"username": "new-owner", "password": "new-password", "role": "owner"},
        ).status_code
        == 403
    )
