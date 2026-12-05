"""One routing contract used by the display gateway and isolated API modules."""

import re

ROLES = ("api", "review", "waveforms", "analysis")
ZHIHU_REVIEW_PREFIX = "/api/review/zhihu"


def service_for(path, method="GET"):
    if path.startswith("/api/analysis") or path == "/api/internal/llm":
        return "analysis"
    if path.startswith("/api/waveforms/") or re.fullmatch(
        r"/api/broadcast/events/[^/]+/waves", path
    ):
        return "waveforms"
    if path.startswith(
        (
            "/api/auth/",
            "/api/settings",
            "/api/jobs",
            "/api/science",
            ZHIHU_REVIEW_PREFIX + "/",
        )
    ):
        return "review"
    if method not in {"GET", "HEAD", "OPTIONS"} and (
        path.startswith(("/api/events", "/api/picks", "/api/stations"))
        or path == "/api/sync"
    ):
        return "review"
    return "api"


def port_for(role, base):
    return base + ROLES.index(role)
