"""Shared HTTP contracts, isolated processes for reads, review, waves and analysis."""

import asyncio
import time
import uuid
from contextlib import asynccontextmanager, ExitStack
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from .routing import service_for, ROLES
from .service_runtime import service_lock
from .liveness import beat
from .task_queue import recover


def create_app(role):
    if role not in ROLES:
        raise ValueError("Unknown API module")
    from .app import app as original, lifespan as base_lifespan
    from .auth import router as auth_router
    from .map_tiles import router as map_router

    @asynccontextmanager
    async def lifespan(app):
        with ExitStack() as locks:
            locks.enter_context(service_lock("http-" + role))
            async with base_lifespan(app):
                app.state.active = {}
                app.state.background = []
                app.state.queue = None
                if role == "waveforms":
                    locks.enter_context(service_lock("presentation-waves"))
                    recover(("waves",))
                    service = app.state.broadcast
                    app.state.queue = service.wave_queue
                    app.state.background = [asyncio.create_task(service.wave_worker())]
                elif role == "analysis":
                    locks.enter_context(service_lock("presentation-reports"))
                    recover(("reports",))
                    service = app.state.catalog_reports
                    service.start()
                    app.state.queue = service.queue
                    app.state.background = [service.worker]

                async def heartbeat():
                    while True:
                        beat(role, ttl=30 if healthy(app) else 0)
                        await asyncio.sleep(2)

                pulse = asyncio.create_task(heartbeat())
                try:
                    yield
                finally:
                    for task in [*app.state.background, pulse]:
                        task.cancel()
                    await asyncio.gather(
                        *app.state.background, pulse, return_exceptions=True
                    )

    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        middleware=list(original.user_middleware),
        exception_handlers=dict(original.exception_handlers),
    )
    app.router.routes = [
        route
        for route in original.routes
        if getattr(route, "path", "").startswith("/api/")
        and not getattr(route, "path", "").startswith(("/api/auth/", "/api/map/"))
        and any(
            service_for(route.path, method) == role
            for method in getattr(route, "methods", {"GET"})
        )
    ]
    # include_router remains explicit: recent FastAPI versions keep lazy router
    # wrappers in .routes instead of flattening their paths into that list.
    if role == "review":
        app.include_router(auth_router)
    if role == "api":
        app.include_router(map_router)
    limits = {"api": 120, "review": 90, "waveforms": 180, "analysis": 240}

    def healthy(app):
        stamp = time.monotonic()
        if any(task.done() for task in app.state.background):
            return False
        queue = app.state.queue
        if queue and queue.claimed_at and stamp - queue.claimed_at > limits[role]:
            return False
        return all(stamp - start < limits[role] for start in app.state.active.values())

    @app.middleware("http")
    async def track(request: Request, call_next):
        if request.url.path in {"/internal/health", "/api/health", "/api/stream"}:
            return await call_next(request)
        if role in {"waveforms", "analysis"} and len(app.state.active) >= (
            8 if role == "waveforms" else 4
        ):
            return JSONResponse(
                {"detail": "该模块繁忙，请稍后重试"},
                status_code=429,
                headers={"Retry-After": "2"},
            )
        key = uuid.uuid4().hex
        app.state.active[key] = time.monotonic()
        try:
            return await call_next(request)
        finally:
            app.state.active.pop(key, None)

    @app.get("/internal/health")
    async def module_health():
        ok = healthy(app)
        return JSONResponse(
            {"module": role, "status": "ok" if ok else "stalled"},
            status_code=200 if ok else 503,
        )

    return app
