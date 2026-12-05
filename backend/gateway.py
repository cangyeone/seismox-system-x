"""Independent display server; route module failures without restarting ingestion."""

import asyncio
from contextlib import asynccontextmanager
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from .config import settings
from .routing import service_for, port_for, ROLES
from .web import mount_web
from .liveness import beat
from .http.admission import ModuleAdmission
from .http.trace import RequestTrace
from .version import VERSION
from .dashboard import Dashboard

HOP = {
    b"connection",
    b"keep-alive",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"te",
    b"trailer",
    b"transfer-encoding",
    b"upgrade",
}


def forwarded_headers(headers):
    connection = {
        p.strip().lower()
        for k, v in headers
        if k.lower() == b"connection"
        for p in v.split(b",")
    }
    return [(k, v) for k, v in headers if k.lower() not in HOP | connection]


@asynccontextmanager
async def lifespan(app):
    app.state.clients = {
        role: httpx.AsyncClient(
            trust_env=False,
            limits=httpx.Limits(
                max_connections=96 if role == "api" else 24,
                max_keepalive_connections=16,
            ),
        )
        for role in ROLES
    }

    async def heartbeat():
        while True:
            try:
                await asyncio.to_thread(beat, "display")
            except OSError:
                pass
            await asyncio.sleep(2)

    app.state.dashboard = Dashboard(
        app.state.clients["api"],
        f"http://127.0.0.1:{port_for('api', settings.service_base_port)}",
    )
    tasks = [
        asyncio.create_task(heartbeat()),
        asyncio.create_task(app.state.dashboard.refresh()),
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(
            *(client.aclose() for client in app.state.clients.values())
        )


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
mount_web(app)
app.add_middleware(ModuleAdmission)
app.add_middleware(RequestTrace, module="display")


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


@app.get("/api/health")
def health():
    return {"status": "ok", "module": "display", "version": VERSION}


@app.get("/api/dashboard")
async def dashboard(request: Request):
    return JSONResponse(
        request.app.state.dashboard.snapshot(), headers={"Cache-Control": "no-store"}
    )


@app.api_route(
    "/api/{path:path}",
    methods=["GET", "HEAD", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
)
async def proxy(path: str, request: Request):
    role = service_for(request.url.path, request.method)
    body = bytearray()
    try:
        async with asyncio.timeout(10):
            async for part in request.stream():
                body.extend(part)
                if len(body) > 1024 * 1024:
                    return JSONResponse(
                        {"detail": "请求内容超过 1 MB"}, status_code=413
                    )
    except TimeoutError:
        return JSONResponse({"detail": "请求上传超时，请重试"}, status_code=408)
    headers = forwarded_headers(request.headers.raw)
    headers = [
        (k, v)
        for k, v in headers
        if k.lower()
        not in {b"x-forwarded-proto", b"x-forwarded-for", b"content-length"}
    ]
    # Shared connection pools must never lend one visitor's login cookie to another.
    # An explicit (possibly empty) Cookie overrides httpx's internal cookie jar.
    if not any(k.lower() == b"cookie" for k, _ in headers):
        headers.append((b"cookie", b""))
    headers.extend(
        [
            (b"x-forwarded-proto", request.url.scheme.encode()),
            (
                b"x-forwarded-for",
                (request.client.host if request.client else "127.0.0.1").encode(),
            ),
        ]
    )
    url = (
        "http://127.0.0.1:"
        + str(port_for(role, settings.service_base_port))
        + request.url.path
    )
    timeout = (
        None
        if path == "stream"
        else (190 if role == "analysis" else 100 if role == "waveforms" else 60)
    )
    try:
        upstream = request.app.state.clients[role].build_request(
            request.method,
            url,
            params=request.query_params.multi_items(),
            headers=headers,
            content=bytes(body),
            timeout=httpx.Timeout(timeout, connect=2, pool=2),
        )
        response = await request.app.state.clients[role].send(upstream, stream=True)
    except httpx.HTTPError:
        return JSONResponse(
            {
                "detail": "该模块暂不可用，守护程序正在恢复；其他模块可继续使用",
                "module": role,
            },
            status_code=503,
            headers={"Retry-After": "2", "Cache-Control": "no-store"},
        )

    async def content():
        try:
            async for chunk in response.aiter_raw():
                yield chunk
        finally:
            await response.aclose()

    output = StreamingResponse(content(), status_code=response.status_code)
    output.raw_headers = forwarded_headers(response.headers.raw)
    return output
