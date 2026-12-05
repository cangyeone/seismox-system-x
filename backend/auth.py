"""HTTP account/session API; persistence and invariants live in accounts."""

import hashlib
import secrets
import time
from typing import Literal
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from .db import connect, one, rows
from .config import settings
from . import accounts
from .accounts import init_auth, password_hash, verify  # noqa: F401 - public compatibility

COOKIE = "seismicx_admin"
TTL = 12 * 3600
router = APIRouter(prefix="/api/auth", tags=["administration"])


def identity(request):
    token = request.cookies.get(COOKIE, "")
    if not token or len(token) > 128:
        return None
    owner = settings.backoffice_owner_id
    return one(
        "SELECT s.token_hash,s.csrf,s.expires,u.id AS user_id,u.username,u.role "
        "FROM admin_user_sessions s JOIN admin_users u ON u.id=s.user_id "
        "WHERE s.token_hash=? AND s.expires>? AND u.enabled=1 "
        "AND (?='' OR (u.id=? AND u.role='owner'))",
        (hashlib.sha256(token.encode()).hexdigest(), time.time(), owner, owner),
    )


def same_origin(request):
    origin = request.headers.get("origin")
    return not origin or origin.rstrip("/") == str(request.base_url).rstrip("/")


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class NewUser(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=8, max_length=128)
    role: Literal["owner", "admin"] = "admin"


class Setup(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=8, max_length=128)
    token: str = Field(min_length=1, max_length=128)


class Credentials(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(default="", max_length=128)


class UserUpdate(BaseModel):
    version: int = Field(ge=1)
    role: Literal["owner", "admin"] | None = None
    enabled: bool | None = None
    password: str = Field(default="", max_length=128)


def bootstrap(username, password):
    """Local first-user initialization only; never overwrite an existing account."""
    NewUser(username=username, password=password)
    init_auth()
    return accounts.create(username, password)


def attempt(request):
    if not same_origin(request):
        raise HTTPException(403, "请从本站后台操作")
    address = request.client.host if request.client else "unknown"
    current = time.time()
    with connect() as db:
        accounts.lock(db)
        db.execute("DELETE FROM login_failures WHERE stamp<?", (current - 300,))
        db.execute("DELETE FROM admin_user_sessions WHERE expires<?", (current,))
        failures = db.execute(
            "SELECT count(*) FROM login_failures WHERE address=?", (address,)
        ).fetchone()[0]
        if failures >= 10:
            raise HTTPException(429, "尝试过多，请 5 分钟后重试")
        # Reserve the attempt before password verification, including parallel requests.
        db.execute("INSERT INTO login_failures VALUES (?,?)", (address, current))
    return address


@router.get("/setup-status")
def setup_status():
    return {"initialized": accounts.initialized()}


@router.post("/setup", status_code=201)
def setup(data: Setup, request: Request):
    address = attempt(request)
    user = accounts.create(data.username, data.password, token=data.token)
    with connect() as db:
        db.execute("DELETE FROM login_failures WHERE address=?", (address,))
    return {
        "ok": True,
        "username": user["username"],
        "message": "初始化完成，请登录后台",
    }


@router.post("/login")
def login(data: Login, request: Request, response: Response):
    address = attempt(request)
    account = one(
        "SELECT * FROM admin_users WHERE username_key=?", (data.username.lower(),)
    )
    valid = verify(
        data.password,
        account["password_hash"] if account else "00" * 16 + ":" + "00" * 64,
    )
    if (
        not account
        or not valid
        or not account["enabled"]
        or not accounts.backoffice_allowed(account)
    ):
        raise HTTPException(401, "用户名或密码不正确")
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    expires = time.time() + TTL
    with connect() as db:
        accounts.lock(db)
        latest = db.execute(
            "SELECT * FROM admin_users WHERE id=?", (account["id"],)
        ).fetchone()
        if (
            not latest
            or not latest["enabled"]
            or not accounts.backoffice_allowed(latest)
            or latest["version"] != account["version"]
        ):
            raise HTTPException(401, "账号已更新，请重新登录")
        db.execute(
            "INSERT INTO admin_user_sessions VALUES (?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), account["id"], csrf, expires),
        )
        db.execute("DELETE FROM login_failures WHERE address=?", (address,))
    response.set_cookie(
        COOKIE,
        token,
        max_age=TTL,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        path="/api",
    )
    return {
        "authenticated": True,
        "user_id": account["id"],
        "username": account["username"],
        "role": account["role"],
        "single_owner": bool(settings.backoffice_owner_id),
        "csrf": csrf,
        "expires": expires,
    }


@router.get("/session")
def session(request: Request):
    user = request.state.admin
    return {
        "authenticated": bool(user),
        **(
            {
                **{
                    k: user[k]
                    for k in ("user_id", "username", "role", "csrf", "expires")
                },
                "single_owner": bool(settings.backoffice_owner_id),
            }
            if user
            else {}
        ),
    }


@router.post("/logout")
def logout(request: Request, response: Response):
    with connect() as db:
        db.execute(
            "DELETE FROM admin_user_sessions WHERE token_hash=?",
            (request.state.admin["token_hash"],),
        )
    response.delete_cookie(COOKIE, path="/api")
    return {"ok": True}


@router.put("/credentials")
def credentials(data: Credentials, request: Request, response: Response):
    if data.password and len(data.password) < 8:
        raise HTTPException(422, "新密码至少 8 位")
    accounts.change(
        request.state.admin["user_id"],
        username=data.username,
        password=data.password,
        current_password=data.current_password,
    )
    response.delete_cookie(COOKIE, path="/api")
    return {"ok": True, "message": "账号已更新，请重新登录；其他用户不受影响"}


@router.get("/users")
def list_users():
    return {
        "items": rows(
            "SELECT id,username,role,enabled,version,created_at,updated_at FROM admin_users ORDER BY created_at,id"
        )
    }


@router.post("/users", status_code=201)
def create_user(data: NewUser, request: Request):
    return accounts.create(
        data.username,
        data.password,
        role=data.role,
        actor_id=request.state.admin["user_id"],
    )


@router.patch("/users/{user_id}")
def update_user(user_id: str, data: UserUpdate, request: Request):
    if data.password and len(data.password) < 8:
        raise HTTPException(422, "新密码至少 8 位")
    return accounts.change(
        user_id, **data.model_dump(), actor_id=request.state.admin["user_id"]
    )
