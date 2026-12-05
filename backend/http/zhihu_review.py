"""Zhihu authorizes catalogue confirmation through a dedicated reviewer session."""

import hashlib
import ipaddress
import secrets
import time
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from ..config import settings
from ..db import audit, connect, now
from ..routing import ZHIHU_REVIEW_PREFIX as PREFIX

CALLBACK = PREFIX + "/auth/callback"
INTENT_COOKIE = "__Secure-seismicx-zhihu-intent"
REVIEW_COOKIE = "__Secure-seismicx-zhihu-review"
INTENT_TTL = 600
REVIEW_TTL = 1800
ZHIHU = "https://openapi.zhihu.com"
router = APIRouter(prefix=PREFIX)


class StartReview(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    version: int = Field(ge=1)
    reason: str = Field(min_length=2, max_length=500)


def configured_origin():
    app_id = settings.zhihu_review_app_id
    if not (app_id.isdecimal() and settings.zhihu_review_app_key.get_secret_value()):
        return None
    try:
        target = urlsplit(settings.zhihu_review_redirect_uri)
        hostname = target.hostname or ""
        try:
            is_public = ipaddress.ip_address(hostname).is_global
        except ValueError:
            is_public = "." in hostname and not hostname.endswith(
                (".local", ".localhost")
            )
        if (
            target.scheme == "https"
            and is_public
            and target.path == CALLBACK
            and not any(
                (target.username, target.password, target.query, target.fragment)
            )
        ):
            return f"https://{target.netloc}"
    except ValueError:
        pass
    return None


def require_origin(request):
    origin = configured_origin()
    if not origin:
        raise HTTPException(503, "知乎登录等待配置公网回调")
    if request.headers.get("origin") != origin:
        raise HTTPException(403, "请在本站人工复核页面操作")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def cookie_hash(request, name):
    value = request.cookies.get(name, "")
    return digest(value) if 32 <= len(value) <= 128 and value.isascii() else None


def set_cookie(response, name, value, age):
    response.set_cookie(
        name,
        value,
        max_age=age,
        path=PREFIX,
        secure=True,
        httponly=True,
        samesite="lax",
    )


def clear_cookie(response, name):
    response.delete_cookie(
        name, path=PREFIX, secure=True, httponly=True, samesite="lax"
    )


def has_session(db, key):
    return (
        key
        and db.execute(
            "SELECT 1 FROM zhihu_review_sessions WHERE token_hash=? AND state_hash IS NULL AND expires>?",
            (key, time.time()),
        ).fetchone()
    )


@router.get("/session")
def zhihu_session(request: Request):
    available = bool(configured_origin())
    active = False
    key = cookie_hash(request, REVIEW_COOKIE)
    if available and key:
        with connect() as db:
            active = bool(has_session(db, key))
    return {"available": available, "authenticated": active}


@router.post("/start")
def zhihu_start(data: StartReview, request: Request, response: Response):
    require_origin(request)
    intent = secrets.token_urlsafe(32)
    state = secrets.token_urlsafe(32)
    expires = time.time() + INTENT_TTL
    with connect() as db:
        event = db.execute(
            "SELECT status FROM events WHERE id=?", (data.event_id,)
        ).fetchone()
        if not event:
            raise HTTPException(404, "事件不存在")
        if event["status"] != "candidate":
            raise HTTPException(409, "该事件已离开待复核目录")
        db.execute("DELETE FROM zhihu_review_sessions WHERE expires<=?", (time.time(),))
        previous = cookie_hash(request, INTENT_COOKIE)
        if previous:
            db.execute(
                "DELETE FROM zhihu_review_sessions WHERE token_hash=? AND state_hash IS NOT NULL",
                (previous,),
            )
        db.execute(
            "INSERT INTO zhihu_review_sessions VALUES (?,?,?,?)",
            (digest(intent), data.event_id, digest(state), expires),
        )
    set_cookie(response, INTENT_COOKIE, intent, INTENT_TTL)
    return {
        "authorization_url": f"{ZHIHU}/authorize?"
        + urlencode(
            {
                "app_id": settings.zhihu_review_app_id,
                "redirect_uri": settings.zhihu_review_redirect_uri,
                "response_type": "code",
                "state": state,
            }
        )
    }


async def exchange_code(code):
    async with httpx.AsyncClient(
        timeout=15, trust_env=False, follow_redirects=False
    ) as client:
        response = await client.post(
            f"{ZHIHU}/access_token",
            data={
                "app_id": settings.zhihu_review_app_id,
                "app_key": settings.zhihu_review_app_key.get_secret_value(),
                "grant_type": "authorization_code",
                "redirect_uri": settings.zhihu_review_redirect_uri,
                "code": code,
            },
        )
        response.raise_for_status()
        payload = response.json()
    if isinstance(payload, dict):
        for item in (payload, payload.get("data"), payload.get("Data")):
            if not isinstance(item, dict):
                continue
            token = item.get("access_token")
            if isinstance(token, str) and token.strip():
                return min(REVIEW_TTL, int(item["expires_in"]))
    raise ValueError("Invalid Zhihu token response")


def callback_response(event_id=None, error=None):
    params = {}
    if event_id:
        params["review_event"] = event_id
    if error:
        params["review_error"] = error
    response = RedirectResponse("/?" + urlencode(params), status_code=303)
    clear_cookie(response, INTENT_COOKIE)
    return response


def consume_intent(key, state):
    with connect() as db:
        event = db.execute(
            "DELETE FROM zhihu_review_sessions WHERE token_hash=? AND state_hash=? AND expires>? RETURNING event_id",
            (key, digest(state), time.time()),
        ).fetchone()
        return event["event_id"] if event else None


def register_session(event_id, age):
    token = secrets.token_urlsafe(32)
    with connect() as db:
        db.execute(
            "INSERT INTO zhihu_review_sessions VALUES (?,?,NULL,?)",
            (digest(token), event_id, time.time() + age),
        )
    return token


@router.get("/auth/callback")
async def zhihu_callback(
    request: Request,
    authorization_code: str | None = Query(None),
    code: str | None = Query(None, include_in_schema=False),
    state: str | None = Query(None),
):
    key = cookie_hash(request, INTENT_COOKIE)
    if not configured_origin() or not key or not state or len(state) > 128:
        return callback_response(error="state")
    event_id = await run_in_threadpool(consume_intent, key, state)
    if not event_id:
        return callback_response(error="state")
    grant = authorization_code or code
    if not grant or len(grant) > 2048:
        return callback_response(event_id, "authorization")
    try:
        age = await exchange_code(grant)
        if age <= 0:
            raise ValueError("Expired Zhihu token")
    except (httpx.HTTPError, ValueError, TypeError, KeyError, OverflowError):
        return callback_response(event_id, "authorization")
    token = await run_in_threadpool(register_session, event_id, age)
    response = callback_response(event_id)
    set_cookie(response, REVIEW_COOKIE, token, age)
    return response


@router.post("/events/{eid}/confirm")
def zhihu_confirm(eid: str, data: Confirmation, request: Request):
    require_origin(request)
    key = cookie_hash(request, REVIEW_COOKIE)
    with connect() as db:
        if not has_session(db, key):
            raise HTTPException(401, "请先通过知乎账号登录")
        event = db.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
        if not event:
            raise HTTPException(404, "事件不存在")
        if not db.execute(
            "UPDATE events SET status='reviewed',version=version+1,updated_at=? "
            "WHERE id=? AND status='candidate' AND version=?",
            (now(), eid, data.version),
        ).rowcount:
            raise HTTPException(409, "事件状态或版本已变化，请刷新后复核")
        updated = dict(db.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone())
        audit(
            db,
            "event",
            eid,
            dict(event),
            updated,
            f"知乎授权确认（会话 {key[:12]}）：{data.reason}",
        )
        from ..science.requests import request_updates

        request_updates(db, eid)
    return {"id": eid, "status": "reviewed", "version": int(updated["version"])}


@router.post("/logout")
def zhihu_logout(request: Request, response: Response):
    require_origin(request)
    key = cookie_hash(request, REVIEW_COOKIE)
    if key:
        with connect() as db:
            db.execute(
                "DELETE FROM zhihu_review_sessions WHERE token_hash=? AND state_hash IS NULL",
                (key,),
            )
    clear_cookie(response, REVIEW_COOKIE)
    return {"ok": True}
