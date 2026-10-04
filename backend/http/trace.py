"""End-to-end request IDs and a field allowlist; no bodies, queries or credentials."""

import asyncio
import re
import time
import uuid
from fastapi.responses import JSONResponse
from ..telemetry import journal
from ..routing import service_for


def route_name(scope):
    # FastAPI's route template excludes actual event/station IDs and unknown URLs.
    route = getattr(scope.get("route"), "path", "")
    return (
        route
        if route and route != "/api/{path:path}"
        else "gateway"
        if route
        else "unmatched"
    )


class RequestTrace:
    def __init__(self, app, module):
        self.app, self.module = app, module

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        incoming = next(
            (v for k, v in scope["headers"] if k.lower() == b"x-request-id"), b""
        )
        request_id = incoming.decode("ascii", errors="ignore")
        if (
            not re.fullmatch(r"[a-f0-9]{32}", request_id)
            or incoming != request_id.encode()
        ):
            request_id = uuid.uuid4().hex
        scope["headers"] = [
            (k, v) for k, v in scope["headers"] if k.lower() != b"x-request-id"
        ]
        scope["headers"].append((b"x-request-id", request_id.encode()))
        scope.setdefault("state", {})["request_id"] = request_id
        started, status, size, sent, outcome = (
            time.monotonic(),
            500,
            0,
            False,
            "complete",
        )

        async def output(message):
            nonlocal status, size, sent
            if message["type"] == "http.response.start":
                sent = True
                status = message["status"]
                message["headers"] = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != b"x-request-id"
                ]
                message["headers"].append((b"x-request-id", request_id.encode()))
            elif message["type"] == "http.response.body":
                size += len(message.get("body", b""))
            await send(message)

        try:
            await self.app(scope, receive, output)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            outcome = type(exc).__name__
            if sent:
                raise  # A partially streamed response cannot be replaced by JSON.
            await JSONResponse(
                {"detail": "服务暂时异常，请凭 X-Request-ID 联系管理员"},
                status_code=500,
                headers={"Cache-Control": "no-store"},
            )(scope, receive, output)
        finally:
            # The allowlist deliberately excludes URL, headers, client IP and exception text.
            journal(self.module).emit(
                {
                    "event": "request",
                    "request_id": request_id,
                    "module": self.module,
                    "owner": service_for(scope.get("path", ""), scope["method"]),
                    "route": route_name(scope),
                    "method": scope["method"],
                    "status": status,
                    "duration_ms": round((time.monotonic() - started) * 1000, 1),
                    "response_bytes": size,
                    "outcome": outcome,
                }
            )
