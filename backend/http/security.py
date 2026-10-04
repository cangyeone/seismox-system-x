"""Consistent authentication, CSRF checks and safe storage error responses."""

import asyncio
import secrets
import re
import sqlite3
from fastapi import Request
from fastapi.responses import JSONResponse
from ..config import settings


async def authenticate(request: Request, call_next):
    from ..auth import identity, same_origin

    path, method = request.url.path, request.method
    relay = path == "/api/internal/llm" and method == "POST"
    if relay and (
        not settings.model_relay_key
        or not secrets.compare_digest(
            request.headers.get("x-seismicx-relay", ""), settings.model_relay_key
        )
    ):
        return JSONResponse({"detail": "服务端模型转发认证失败"}, status_code=401)
    try:
        request.state.admin = (
            await asyncio.to_thread(identity, request)
            if path.startswith("/api/") and path not in {"/api/health", "/api/ready"}
            else None
        )
    except sqlite3.OperationalError as exc:
        return await storage_unavailable(request, exc)
    public_read = method in ("GET", "HEAD") and (
        path
        in {
            "/api/health",
            "/api/ready",
            "/api/overview",
            "/api/stations",
            "/api/events",
            "/api/catalog/export",
            "/api/stream",
            "/api/auth/session",
            "/api/broadcast/feed",
            "/api/analysis/report",
        }
        or re.fullmatch(r"/api/(events|waveforms)/[^/]+", path)
        or re.fullmatch(r"/api/broadcast/events/[^/]+/(brief|waves)", path)
        or re.fullmatch(r"/api/map/tiles/[^/]+/-?\d+/-?\d+/-?\d+", path)
    )
    public_post = method == "POST" and (
        path in {"/api/auth/login", "/api/analysis", "/api/analysis/report"}
        or relay
        or re.fullmatch(r"/api/broadcast/events/[^/]+/(brief|waves)", path)
    )
    if (
        path.startswith("/api/")
        and not (public_read or public_post)
        and not request.state.admin
    ):
        return JSONResponse({"detail": "请登录后台管理"}, status_code=401)
    if (
        request.state.admin
        and method not in ("GET", "HEAD", "OPTIONS")
        and path != "/api/auth/login"
    ):
        if not same_origin(request) or not secrets.compare_digest(
            request.headers.get("x-csrf-token", ""), request.state.admin["csrf"]
        ):
            return JSONResponse(
                {"detail": "登录校验已失效，请刷新页面"}, status_code=403
            )
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    if path.startswith("/api/") and not (
        path.startswith("/api/map/tiles/") and response.status_code == 200
    ):
        response.headers["Cache-Control"] = "no-store"
    return response


async def value_error(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=422)


async def storage_unavailable(request, exc):
    # Storage faults must be explicit and must never leak filesystem/SQL details.
    return JSONResponse(
        {"detail": "数据存储暂不可用，请稍后重试"},
        status_code=503,
        headers={"Retry-After": "2", "Cache-Control": "no-store"},
    )


def install_security(app):
    app.middleware("http")(authenticate)
    app.add_exception_handler(ValueError, value_error)
    app.add_exception_handler(sqlite3.OperationalError, storage_unavailable)
