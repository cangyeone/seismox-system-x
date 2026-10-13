"""Local health facts; optional model/network failures do not invalidate API readiness."""

import shutil
import time
from .liveness import read, expired
from .config import settings
from .message_bus import enabled as message_bus_enabled
from .db import one, rows, state, now


def ready():
    one("SELECT id FROM events LIMIT 1")
    return {"status": "ready", "time": now()}


def snapshot():
    ready()
    services = {}
    names = [
        "display",
        "api",
        "review",
        "waveforms",
        "analysis",
        "briefs",
        "worker",
        "magnitude",
        "quality",
        "refinement",
        "training",
        "collector",
        "feeds",
        "storage",
        "archive",
    ]
    if message_bus_enabled():
        names.extend(
            [
                "bus-publish",
                "bus-waveforms",
                "bus-association",
                "bus-catalog",
                "metrics",
            ]
        )
    if settings.edge_enabled:
        names.extend(["edge", "edge-association"])
    if settings.backfill_enabled:
        names.append("backfill")
    for optional in ("watchdog", "guardian"):
        if read(optional):
            names.append(optional)
    for name in names:
        lease = read(name)
        key = "collector-storage" if name == "storage" else name
        if settings.stream_cluster_enabled and name in {"edge", "edge-association"}:
            key += ":" + settings.node_id
        value = state(key) or {}
        try:
            age = max(0, time.monotonic() - lease["monotonic"]) if lease else None
        except (KeyError, TypeError):
            age = None
        services[name] = {
            "status": "stale"
            if expired(lease, lease.get("pid") if lease else None)
            else "ok",
            "age_seconds": round(age, 1) if age is not None else None,
            "has_error": bool(
                value.get("error")
                or value.get("errors")
                or (lease or {}).get("error")
                or (name.startswith("bus-") and (lease or {}).get("connected") is False)
            ),
        }
    shards = (state("collector") or {}).get("shard_status", [])
    for shard in shards:
        lease = read(f"collector-shard-{shard['shard']}")
        shard["healthy"] = bool(shard.get("pid")) and not expired(
            lease, shard.get("pid")
        )
    disk = shutil.disk_usage(settings.data_dir)
    degraded = (
        any(v["status"] != "ok" or v["has_error"] for v in services.values())
        or any(not s["healthy"] for s in shards)
        or disk.free < 2 * 1024**3
    )
    return {
        "status": "degraded" if degraded else "ok",
        "time": now(),
        "database": "ok",
        "services": services,
        "shards": [
            {
                k: s.get(k)
                for k in (
                    "shard",
                    "pid",
                    "healthy",
                    "restarts",
                    "last_restart_reason",
                    "received",
                    "dropped",
                )
            }
            for s in shards
        ],
        "queues": rows(
            "SELECT lane,status,count(*) AS count FROM presentation_tasks GROUP BY lane,status"
        ),
        "scientific_jobs": rows(
            "SELECT status,count(*) AS count FROM jobs WHERE status IN ('queued','running') GROUP BY status"
        ),
        "disk_free_gb": round(disk.free / 1024**3, 2),
        "disk_low": disk.free < 2 * 1024**3,
    }
