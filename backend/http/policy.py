"""Access classification shared by enforcement and generated API documentation."""

import re
from ..routing import ZHIHU_REVIEW_PREFIX


def access_for(path, method):
    method = method.upper()
    if path == "/api/auth/users" or path.startswith("/api/auth/users/"):
        return "owner"
    if path == "/api/internal/llm" and method == "POST":
        return "relay"
    if path == "/api/analysis" and method == "POST":
        return "conditional"
    if method == "POST" and re.fullmatch(
        ZHIHU_REVIEW_PREFIX + r"/events/[^/]+/confirm", path
    ):
        return "zhihu-review"
    if (method, path.removeprefix(ZHIHU_REVIEW_PREFIX)) in {
        ("GET", "/session"),
        ("GET", "/auth/callback"),
        ("POST", "/start"),
        ("POST", "/logout"),
    } and path.startswith(ZHIHU_REVIEW_PREFIX + "/"):
        return "public"
    if method in ("GET", "HEAD") and (
        path
        in {
            "/api/health",
            "/api/dashboard",
            "/api/system/profile",
            "/api/ready",
            "/api/overview",
            "/api/stations",
            "/api/events",
            "/api/catalog/export",
            "/api/stream",
            "/api/auth/session",
            "/api/auth/setup-status",
            "/api/broadcast/feed",
            "/api/analysis/report",
        }
        or re.fullmatch(r"/api/(events|waveforms)/[^/]+", path)
        or re.fullmatch(r"/api/broadcast/events/[^/]+/(brief|waves)", path)
        or re.fullmatch(r"/api/map/tiles/[^/]+/-?\d+/-?\d+/-?\d+", path)
        or path == "/api/map/tiles/{kind}/{z}/{x}/{y}"
    ):
        return "public"
    if method == "POST" and (
        path in {"/api/auth/login", "/api/auth/setup", "/api/analysis/report"}
        or re.fullmatch(r"/api/broadcast/events/[^/]+/(brief|waves)", path)
    ):
        return "public"
    return "admin"
