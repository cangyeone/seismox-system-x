"""Multi-user authorization, first-user races and migration invariants."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import time
import pytest
from fastapi.testclient import TestClient
from backend.app import app
from backend.config import settings
from backend.db import init_db, connect, rows, one
from backend.auth import bootstrap
from backend import accounts


@pytest.fixture
def empty(tmp_path, monkeypatch):
    for key, value in settings.model_dump().items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(settings, "database_url", "")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "auto_sync", False)
    init_db()
    accounts.init_auth()
    return tmp_path


def login(client, username="owner", password="fixture-password"):
    r = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert r.status_code == 200, r.text
    client.headers["X-CSRF-Token"] = r.json()["csrf"]
    return r.json()


def test_first_user_setup_and_token_expiry(empty):
    with TestClient(app) as client:
        assert client.get("/api/auth/setup-status").json() == {"initialized": False}
        data = {
            "username": "owner",
            "password": "fixture-password",
            "token": "not-issued",
        }
        assert client.post("/api/auth/setup", json=data).status_code == 403
        old = accounts.setup_token()
        data["token"] = accounts.setup_token()
        assert (
            client.post("/api/auth/setup", json={**data, "token": old}).status_code
            == 403
        )
        with connect() as db:
            db.execute("UPDATE admin_setup SET expires=?", (time.time() - 1,))
        assert client.post("/api/auth/setup", json=data).status_code == 403
        data["token"] = accounts.setup_token()
        assert (
            client.post(
                "/api/auth/setup",
                json=data,
                headers={"Origin": "https://other.example"},
            ).status_code
            == 403
        )
        assert client.post("/api/auth/setup", json=data).status_code == 201
        assert client.get("/api/auth/session").json() == {"authenticated": False}
        assert client.get("/api/auth/setup-status").json() == {"initialized": True}
        assert client.post("/api/auth/setup", json=data).status_code == 409
        with pytest.raises(accounts.AccountError):
            accounts.setup_token()
        with pytest.raises(accounts.AccountError):
            bootstrap("replacement", "new-password")
        assert login(client)["role"] == "owner"
        assert not rows("SELECT * FROM admin_setup")
        assert data["token"] not in json.dumps(rows("SELECT * FROM audit"))


def test_user_permissions_and_independent_sessions(empty):
    owner = bootstrap("owner", "fixture-password")
    with TestClient(app) as client, TestClient(app) as other:
        login(client)
        assert other.get("/api/auth/users").status_code == 401
        r = client.post(
            "/api/auth/users",
            json={"username": "operator", "password": "other-password"},
        )
        assert r.status_code == 201
        user = r.json()
        assert "password_hash" not in r.text
        assert (
            client.post(
                "/api/auth/users",
                json={"username": "OPERATOR", "password": "other-password"},
            ).status_code
            == 409
        )
        login(other, "OPERATOR", "other-password")
        assert other.get("/api/settings").status_code == 200
        assert other.get("/api/auth/users").status_code == 403
        assert (
            other.post(
                "/api/auth/users",
                json={"username": "intruder", "password": "not-allowed"},
            ).status_code
            == 403
        )
        assert (
            other.patch(
                f"/api/auth/users/{owner['id']}", json={"version": 1, "enabled": False}
            ).status_code
            == 403
        )
        assert (
            client.patch(
                f"/api/auth/users/{user['id']}",
                json={"version": 1, "enabled": False},
                headers={"X-CSRF-Token": "wrong"},
            ).status_code
            == 403
        )
        r = client.patch(
            f"/api/auth/users/{user['id']}", json={"version": 1, "enabled": False}
        )
        assert r.status_code == 200
        assert other.get("/api/settings").status_code == 401
        assert (
            other.post(
                "/api/auth/login",
                json={"username": "operator", "password": "other-password"},
            ).status_code
            == 401
        )
        assert client.get("/api/settings").status_code == 200
        assert (
            client.patch(
                f"/api/auth/users/{user['id']}", json={"version": 1, "enabled": True}
            ).status_code
            == 409
        )
        assert (
            client.patch(
                f"/api/auth/users/{user['id']}",
                json={"version": 2, "enabled": True, "password": "reset-password"},
            ).status_code
            == 200
        )
        login(other, "operator", "reset-password")
        assert (
            other.put(
                "/api/auth/credentials",
                json={
                    "username": "renamed",
                    "current_password": "reset-password",
                    "password": "self-password",
                },
            ).status_code
            == 200
        )
        assert client.get("/api/settings").status_code == 200
        login(other, "renamed", "self-password")
        assert (
            client.patch(
                f"/api/auth/users/{owner['id']}", json={"version": 1, "role": "admin"}
            ).status_code
            == 409
        )
        assert (
            client.patch(
                f"/api/auth/users/{owner['id']}", json={"version": 1, "enabled": False}
            ).status_code
            == 409
        )
        assert (
            client.patch(
                f"/api/auth/users/{user['id']}", json={"version": 4, "role": "owner"}
            ).status_code
            == 200
        )
        assert other.get("/api/auth/users").status_code == 401
        login(other, "renamed", "self-password")
        assert other.get("/api/auth/users").status_code == 200
        audit = json.dumps(rows("SELECT * FROM audit"))
        assert all(
            x not in audit
            for x in [
                "fixture-password",
                "self-password",
                "password_hash",
                "reset-password",
            ]
        )


def legacy_upgrade_invariants():
    digest = accounts.password_hash("original-password")
    with connect() as db:
        db.execute("INSERT INTO admin_account VALUES (1,?,?)", ("yuziye", digest))
        db.execute(
            "INSERT INTO admin_sessions VALUES (?,?,?)",
            (hashlib.sha256(b"old-token").hexdigest(), "old-csrf", time.time() + 100),
        )
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: accounts.init_auth(), range(4)))
    user = one("SELECT * FROM admin_users")
    assert user["username"] == "yuziye" and user["password_hash"] == digest
    assert user["role"] == "owner" and len(rows("SELECT * FROM admin_users")) == 1
    assert not rows("SELECT * FROM admin_account") and not rows(
        "SELECT * FROM admin_sessions"
    )
    with TestClient(app) as client:
        assert (
            client.get(
                "/api/settings", headers={"Cookie": "seismicx_admin=old-token"}
            ).status_code
            == 401
        )
        login(client, "yuziye", "original-password")
    accounts.change(
        user["id"], username="renamed", current_password="original-password"
    )
    accounts.init_auth()
    assert one("SELECT username FROM admin_users")["username"] == "renamed"


def test_legacy_upgrade_preserves_hash_and_revokes_unbound_sessions(empty):
    legacy_upgrade_invariants()


def race_invariants():
    token = accounts.setup_token()

    def create(n):
        try:
            return accounts.create(f"owner{n}", "fixture-password", token=token)
        except accounts.AccountError:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        created = [u for u in pool.map(create, range(4)) if u]
    assert len(created) == 1
    first = created[0]
    second = accounts.create(
        "second-owner", "fixture-password", actor_id=first["id"], role="owner"
    )

    def demote(user):
        try:
            accounts.change(user["id"], version=1, role="admin", actor_id=user["id"])
            return True
        except accounts.AccountError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(demote, [first, second])) == 1
    assert (
        one("SELECT count(*) AS n FROM admin_users WHERE enabled=1 AND role='owner'")[
            "n"
        ]
        == 1
    )


def test_simultaneous_setup_and_last_owner_protection(empty):
    race_invariants()


def test_setup_rate_limit(empty):
    with TestClient(app) as client:
        for _ in range(10):
            assert (
                client.post(
                    "/api/auth/setup",
                    json={
                        "username": "owner",
                        "password": "fixture-password",
                        "token": "invalid",
                    },
                ).status_code
                == 403
            )
        assert (
            client.post(
                "/api/auth/setup",
                json={
                    "username": "owner",
                    "password": "fixture-password",
                    "token": "invalid",
                },
            ).status_code
            == 429
        )


def test_login_cannot_race_password_reset(empty, monkeypatch):
    user = bootstrap("owner", "fixture-password")
    from backend import auth

    real_verify = auth.verify

    def racing_verify(password, stored):
        valid = real_verify(password, stored)
        accounts.change(user["id"], password="new-password", recovery=True)
        return valid

    monkeypatch.setattr(auth, "verify", racing_verify)
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/auth/login",
                json={"username": "owner", "password": "fixture-password"},
            ).status_code
            == 401
        )
    assert not rows("SELECT * FROM admin_user_sessions")
