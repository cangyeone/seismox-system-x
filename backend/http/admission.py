"""Bound concurrent requests per module, including body upload and response streaming."""

from fastapi.responses import JSONResponse
from ..routing import service_for

DEFAULT_LIMITS = {"api": 64, "stream": 24, "review": 24, "waveforms": 8, "analysis": 4}


class ModuleAdmission:
    def __init__(self, app, limits=None):
        self.app = app
        self.limits = dict(DEFAULT_LIMITS if limits is None else limits)
        self.active = {name: 0 for name in self.limits}

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (
            scope["type"] != "http"
            or not path.startswith("/api/")
            or path in {"/api/health", "/api/dashboard"}
        ):
            await self.app(scope, receive, send)
            return
        key = "stream" if path == "/api/stream" else service_for(path, scope["method"])
        # This check/increment has no await and runs on this process's event loop.
        if self.active[key] >= self.limits[key]:
            response = JSONResponse(
                {"detail": "该模块繁忙，请稍后重试", "module": key},
                status_code=429,
                headers={"Retry-After": "2", "Cache-Control": "no-store"},
            )
            await response(scope, receive, send)
            return
        self.active[key] += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.active[key] -= 1
