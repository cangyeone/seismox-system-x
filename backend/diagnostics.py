"""Bounded, read-only operational facts, exposed only through administrator routes."""

import json
from .config import settings

FIELDS = {
    "time",
    "pid",
    "event",
    "request_id",
    "module",
    "owner",
    "route",
    "method",
    "status",
    "duration_ms",
    "response_bytes",
    "outcome",
    "dropped_before",
    "old_pid",
    "service_pid",
    "healthy",
    "ok",
}
NAMES = ("display", "api", "review", "waveforms", "analysis", "watchdog", "guardian")


def recent(limit=100):
    entries = []
    for name in NAMES:
        path = settings.data_dir / "diagnostics" / (name + ".jsonl")
        try:
            with path.open("rb") as handle:
                handle.seek(0, 2)
                size = handle.tell()
                handle.seek(max(0, size - 128 * 1024))
                data = handle.read(128 * 1024)
            for line in data.splitlines():
                try:
                    value = json.loads(line)
                    if isinstance(value, dict) and isinstance(
                        value.get("time"), (int, float)
                    ):
                        entries.append({k: v for k, v in value.items() if k in FIELDS})
                except (ValueError, TypeError):
                    continue
        except OSError:
            continue
    entries.sort(key=lambda v: v["time"], reverse=True)
    return {
        "entries": entries[:limit],
        "scope": "current-local-log-tails",
        "notice": "诊断日志可轮转或丢弃；科学修改审计以目录数据库 audit 为准。",
    }
