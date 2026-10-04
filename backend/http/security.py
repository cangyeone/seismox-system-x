"""Consistent authentication, CSRF checks and safe storage error responses."""

import asyncio
import secrets
from ..db import STORAGE_ERRORS
from fastapi import Request
from fastapi.responses import JSONResponse
from ..config import settings
from .policy import access_for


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
    except STORAGE_ERRORS as exc:
        return await storage_unavailable(request, exc)
    if (
        path.startswith("/api/")
        and access_for(path, method) in {"admin", "owner"}
        and not request.state.admin
    ):
        return JSONResponse({"detail": "请登录后台管理"}, status_code=401)
    if access_for(path, method) == "owner" and request.state.admin["role"] != "owner":
        return JSONResponse({"detail": "仅账号管理员可以管理用户"}, status_code=403)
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
    from ..accounts import AccountError

    async def account_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    app.add_exception_handler(AccountError, account_error)
    app.add_exception_handler(ValueError, value_error)
    for error in STORAGE_ERRORS:
        app.add_exception_handler(error, storage_unavailable)
