"""Supervised, rate-limited archive repair. No central DB or message-broker dependency."""

import hashlib
import io
import json
import logging
import os
import time
import uuid
import httpx
from .config import settings
from . import capture_store
from .capture_gaps import plan, uncovered
from .db import now
from .liveness import beat


def claim(stamp=None):
    stamp = time.time() if stamp is None else stamp
    with capture_store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            """SELECT g.* FROM capture_gaps g JOIN stations s ON s.id=g.station_id
            WHERE s.enabled=1 AND g.status IN ('queued','retry') AND g.next_attempt<=?
            ORDER BY g.next_attempt,g.created_at LIMIT 1""",
            (stamp,),
        ).fetchone()
        if not row:
            return None
        job = dict(row)
        job["token"] = uuid.uuid4().hex
        job["attempts"] += 1
        con.execute(
            "UPDATE capture_gaps SET status='running',token=?,lease_until=?,attempts=attempts+1,updated_at=? WHERE id=?",
            (job["token"], stamp + 180, stamp, job["id"]),
        )
        return job


def download(job):
    from obspy import read, UTCDateTime
    import numpy as np
    from .sources import get, PROVIDERS

    if job["provider"] not in PROVIDERS:
        raise ValueError("No configured FDSN archive for station provider")
    net, sta, loc, cha = job["channel_id"].split(".")
    remaining = json.loads(job["remaining"])
    start, end = min(p[0] for p in remaining), max(p[1] for p in remaining)
    response = get(
        PROVIDERS[job["provider"]] + "/fdsnws/dataselect/1/query",
        {
            "net": net,
            "sta": sta,
            "loc": loc or "--",
            "cha": cha,
            "start": str(UTCDateTime(start)),
            "end": str(UTCDateTime(end)),
            "nodata": 404,
        },
        timeout=30,
    )
    stream = read(io.BytesIO(response.content), format="MSEED")
    if not stream or any(t.id != job["channel_id"] for t in stream):
        raise ValueError("Archive returned a different or empty channel")
    if any(
        t.stats.sampling_rate <= 0
        or not np.isfinite(t.data).all()
        or np.ma.is_masked(t.data)
        for t in stream
    ):
        raise ValueError("Archive returned invalid samples")
    stream.trim(UTCDateTime(start), UTCDateTime(end), nearest_sample=False)
    if not stream:
        raise ValueError("Archive returned no samples inside the requested window")
    return stream


def commit_samples(job, stream, stamp=None):
    from .service_runtime import capture_write_lock

    with capture_write_lock():
        return _commit_samples(job, stream, stamp)


def _commit_samples(job, stream, stamp=None):
    from .events import emit
    from .edge.archive import ArchiveBatch

    stamp = time.time() if stamp is None else stamp
    spans = [
        (
            float(t.stats.starttime),
            float(t.stats.starttime) + t.stats.npts / t.stats.sampling_rate,
        )
        for t in stream
    ]
    remaining = uncovered(
        json.loads(job["remaining"]),
        spans,
        tolerance=min(0.01, min(0.5 / t.stats.sampling_rate for t in stream)),
    )
    buffer = io.BytesIO()
    stream.write(buffer, format="MSEED")
    raw = buffer.getvalue()
    digest = hashlib.sha256(raw).hexdigest()
    folder = settings.data_dir / "waveforms"
    folder.mkdir(exist_ok=True)
    path = folder / f"repair-{job['id']}-{digest[:16]}.mseed"
    temporary = path.with_suffix("." + job["token"] + ".tmp")
    try:
        with temporary.open("wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
        ArchiveBatch.durable([path], folder)
    finally:
        temporary.unlink(missing_ok=True)
    start, end = (
        str(min(t.stats.starttime for t in stream)),
        str(max(t.stats.endtime for t in stream)),
    )
    index = (str(path), job["station_id"], start, end, "FDSN-repair", now())
    with capture_store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        owned = con.execute(
            "SELECT 1 FROM capture_gaps WHERE id=? AND token=? AND status='running' AND lease_until>?",
            (job["id"], job["token"], stamp),
        ).fetchone()
        if not owned:
            raise RuntimeError("Gap lease expired; stale repair cannot commit")
        con.execute(
            "INSERT INTO waveform_files VALUES (?,?,?,?,?,?) ON CONFLICT(path) DO NOTHING",
            index,
        )
        con.execute(
            "INSERT INTO archive_offsets VALUES (?,?) ON CONFLICT(path) DO NOTHING",
            (str(path), len(raw)),
        )
        if settings.capture_spool:
            emit(
                con,
                "seismicx.waveform.ready",
                {
                    "indexes": [index],
                    "repair": True,
                    "segments": {
                        str(path): {"offset": 0, "length": len(raw), "sha256": digest}
                    },
                },
                event_id="repair:" + job["id"] + ":" + digest,
            )
        status = (
            "filled"
            if not remaining
            else "unavailable"
            if job["attempts"] >= settings.backfill_max_attempts
            else "retry"
        )
        con.execute(
            """UPDATE capture_gaps SET status=?,remaining=?,token=NULL,lease_until=NULL,
            recovered_bytes=recovered_bytes+?,last_error=?,updated_at=?,next_attempt=? WHERE id=?""",
            (
                status,
                json.dumps(remaining),
                len(raw),
                None if not remaining else "archive coverage incomplete",
                stamp,
                stamp + min(900, 15 * 2 ** min(job["attempts"], 6)),
                job["id"],
            ),
        )
    return {"status": status, "remaining": remaining, "bytes": len(raw)}


def fail(job, exc):
    stamp = time.time()
    delay = min(900, 15 * 2 ** min(job["attempts"], 6))
    # Server throttling is retriable; never bypass public archive limits.
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (
        429,
        503,
    ):
        try:
            delay = min(
                3600, max(delay, float(exc.response.headers.get("retry-after", 60)))
            )
        except ValueError:
            delay = max(delay, 60)
    with capture_store.connect() as con:
        con.execute(
            """UPDATE capture_gaps SET status=?,token=NULL,lease_until=NULL,last_error=?,next_attempt=?,updated_at=?
            WHERE id=? AND token=? AND status='running'""",
            (
                "unavailable"
                if job["attempts"] >= settings.backfill_max_attempts
                else "retry",
                type(exc).__name__,
                stamp + delay,
                stamp,
                job["id"],
                job["token"],
            ),
        )


def process_one():
    from .storage_state import problem
    import shutil

    # Reuse the independent storage monitor. Never rescan the waveform tree per request.
    if problem() or shutil.disk_usage(settings.data_dir).free < 2 * 1024**3:
        beat("backfill", ttl=120, phase="waiting_for_storage")
        return False
    job = claim()
    if not job:
        return False
    beat("backfill", ttl=120, phase="requesting", job=job["id"])
    try:
        commit_samples(job, download(job))
    except Exception as exc:
        fail(job, exc)
        logging.warning("Archive repair %s deferred: %s", job["id"], type(exc).__name__)
    return True


def main():
    from .service_runtime import service_lock

    if not settings.backfill_enabled or (
        settings.database_url and not settings.capture_spool
    ):
        raise SystemExit("Backfill needs enabled, collector-owned local storage")
    capture_store.init_db()
    with service_lock("backfill"):
        planned = 0
        while True:
            beat("backfill", ttl=120, phase="planning")
            if time.monotonic() - planned > 15:
                plan()
                planned = time.monotonic()
            worked = process_one()
            time.sleep(settings.backfill_request_interval_seconds if worked else 5)


if __name__ == "__main__":
    main()
