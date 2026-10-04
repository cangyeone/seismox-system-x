"""Local health facts; optional model/network failures do not invalidate API readiness."""

import shutil
from datetime import datetime, timezone
from .config import settings
from .db import one, rows, state, now


def ready():
    one("SELECT id FROM events LIMIT 1")
    return {"status": "ready", "time": now()}


def snapshot():
    ready()
    services = {}
    limits = {"worker": 30, "collector": 180, "feeds": 30, "enrichment": 30}
    if settings.edge_enabled:
        limits["edge"] = max(180, settings.edge_interval_seconds * 3)
    for name, limit in limits.items():
        value = state(name) or {}
        try:
            age = max(
                0,
                (
                    datetime.now(timezone.utc)
                    - datetime.fromisoformat(value["heartbeat"].replace("Z", "+00:00"))
                ).total_seconds(),
            )
        except (KeyError, TypeError, ValueError):
            age = None
        services[name] = {
            "status": "ok" if age is not None and age <= limit else "stale",
            "age_seconds": round(age, 1) if age is not None else None,
            "has_error": bool(value.get("error") or value.get("errors")),
        }
    disk = shutil.disk_usage(settings.data_dir)
    degraded = (
        any(v["status"] != "ok" or v["has_error"] for v in services.values())
        or disk.free < 2 * 1024**3
    )
    return {
        "status": "degraded" if degraded else "ok",
        "time": now(),
        "database": "ok",
        "services": services,
        "queues": rows(
            "SELECT lane,status,count(*) AS count FROM presentation_tasks GROUP BY lane,status"
        ),
        "scientific_jobs": rows(
            "SELECT status,count(*) AS count FROM jobs WHERE status IN ('queued','running') GROUP BY status"
        ),
        "disk_free_gb": round(disk.free / 1024**3, 2),
        "disk_low": disk.free < 2 * 1024**3,
    }
