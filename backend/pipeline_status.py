"""Authenticated operational view of infrastructure contracts, without credentials."""

import time
from . import db, capture_store
from .config import settings
from .adapters.database import database, dialect
from .message_bus import backend_name


def snapshot():
    gaps = []
    recent = []
    with capture_store.connect(timeout=2) as con:
        pins = con.execute(
            "SELECT count(DISTINCT path) FROM capture_file_pins"
        ).fetchone()[0]
        if settings.backfill_enabled:
            gaps = [
                dict(r)
                for r in con.execute(
                    "SELECT status,count(*) AS count,MIN(created_at) AS oldest FROM capture_gaps GROUP BY status"
                )
            ]
            recent = [
                dict(r)
                for r in con.execute(
                    "SELECT id,station_id,channel_id,status,attempts,since_time,until_time,remaining,last_error FROM capture_gaps WHERE status!='filled' ORDER BY created_at DESC LIMIT 20"
                )
            ]
    with db.connect(timeout=2) as con:
        stamp = dialect(con).clock(con)
        workers = [
            dict(r)
            for r in con.execute(
                "SELECT c.job_id,c.owner,c.expires_at,c.attempts FROM job_claims c JOIN jobs j ON j.id=c.job_id WHERE j.status='running' ORDER BY c.expires_at LIMIT 100"
            )
        ]
    from .edge.cluster_status import snapshot as cluster_snapshot
    from .hot_waveforms import status as hot_status

    return {
        "stream_cluster": cluster_snapshot(),
        "hot_waveforms": hot_status(),
        "contracts": {"database": 1, "queue": 1, "objects": 1, "scientific_inputs": 1},
        "database": {"backend": database().name, "distributed": database().distributed},
        "queue": {
            "backend": backend_name(),
            "delivery": "at-least-once",
            "effects": "transactional-inbox",
        },
        "storage": {
            "backend": settings.object_backend,
            "shared": settings.object_backend == "s3",
            "pinned_capture_files": pins,
            "local": capture_store.state("storage:local"),
            "external": capture_store.state("storage:external"),
        },
        "backfill": {
            "enabled": settings.backfill_enabled,
            "summary": gaps,
            "recent": recent,
            "request_interval_seconds": settings.backfill_request_interval_seconds,
            "lookback_hours": settings.backfill_lookback_hours,
            "queue_capacity": settings.backfill_queue_capacity,
        },
        "workers": workers,
        "database_time": stamp,
        "time": time.time(),
    }
