"""Capture-owned gap ledger. Live ingestion never waits for an archive or central DB.

Intervals are half-open UTC epoch seconds, per exact SEED channel. The hot path
coalesces pending ranges in one row/channel; a bounded planner creates small jobs.
Missing data remains missing until actual finite samples cover every requested span.
"""

import hashlib
import json
import time
from .config import settings
from . import capture_store


def observe(con, observations):
    """Commit channel progress in the SAME transaction as bytes/cursors/outbox."""
    if not settings.backfill_enabled:
        return
    stamp = time.time()
    for station_id, trace in observations:
        if not trace.stats.npts or trace.stats.sampling_rate <= 0:
            continue
        start = float(trace.stats.starttime)
        end = start + trace.stats.npts / trace.stats.sampling_rate
        row = con.execute(
            "SELECT * FROM capture_channels WHERE station_id=? AND channel_id=?",
            (station_id, trace.id),
        ).fetchone()
        if not row:
            con.execute(
                "INSERT INTO capture_channels(station_id,channel_id,received_end,repair_until,seen_at) VALUES (?,?,?,?,?)",
                (station_id, trace.id, end, end, stamp),
            )
            continue
        lo, hi = row["pending_start"], row["pending_end"]
        if start - row["received_end"] > max(0.01, 1.5 / trace.stats.sampling_rate):
            lo = min(lo, row["received_end"]) if lo is not None else row["received_end"]
            hi = max(hi, start) if hi is not None else start
        con.execute(
            "UPDATE capture_channels SET received_end=MAX(received_end,?),seen_at=?,pending_start=?,pending_end=? WHERE station_id=? AND channel_id=?",
            (end, stamp, lo, hi, station_id, trace.id),
        )


def plan(limit=100, stamp=None):
    stamp = time.time() if stamp is None else stamp
    cutoff = stamp - settings.backfill_lookback_hours * 3600
    horizon = stamp - settings.backfill_delay_seconds
    added = 0
    with capture_store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        # No job silently disappears on expiry; the ledger records that recovery failed.
        con.execute(
            "UPDATE capture_gaps SET status='expired',last_error='outside recovery horizon',updated_at=? WHERE status IN ('queued','retry') AND until_time<?",
            (stamp, cutoff),
        )
        con.execute(
            """UPDATE capture_gaps SET status=CASE WHEN until_time<? THEN 'expired'
            WHEN attempts>=? THEN 'unavailable' ELSE 'retry' END,
            token=NULL,lease_until=NULL,updated_at=?,last_error='repair lease expired'
            WHERE status='running' AND lease_until<?""",
            (cutoff, settings.backfill_max_attempts, stamp, stamp),
        )
        pending = con.execute(
            "SELECT count(*) FROM capture_gaps WHERE status IN ('queued','retry','running')"
        ).fetchone()[0]
        capacity = min(limit, max(0, settings.backfill_queue_capacity - pending))
        rows = con.execute(
            """SELECT c.*,s.provider FROM capture_channels c JOIN stations s ON s.id=c.station_id
            WHERE s.enabled=1 AND (c.pending_start IS NOT NULL OR
            (c.received_end<? AND c.repair_until<?))
            ORDER BY c.planned_at,c.station_id,c.channel_id LIMIT ?""",
            (horizon, horizon, max(1, capacity)),
        ).fetchall()
        for row in rows:
            if added >= capacity:
                break
            explicit = row["pending_start"] is not None
            raw_start = (
                row["pending_start"]
                if explicit
                else max(row["received_end"], row["repair_until"])
            )
            raw_end = row["pending_end"] if explicit else horizon
            start = max(raw_start, cutoff)
            end = min(raw_end, start + settings.backfill_window_seconds, horizon)
            if end <= start:
                # Future/young gaps wait for the archive to catch up.
                if raw_end < cutoff:
                    con.execute(
                        "UPDATE capture_channels SET unrecoverable_seconds=unrecoverable_seconds+?,pending_start=NULL,pending_end=NULL,planned_at=? WHERE station_id=? AND channel_id=?",
                        (
                            max(0, raw_end - raw_start),
                            stamp,
                            row["station_id"],
                            row["channel_id"],
                        ),
                    )
                continue
            key = hashlib.sha256(
                f"{row['station_id']}|{row['channel_id']}|{start:.6f}|{end:.6f}".encode()
            ).hexdigest()
            con.execute(
                """INSERT INTO capture_gaps(id,station_id,channel_id,provider,since_time,until_time,remaining,created_at,updated_at,next_attempt)
                VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                (
                    key,
                    row["station_id"],
                    row["channel_id"],
                    row["provider"],
                    start,
                    end,
                    json.dumps([[start, end]]),
                    stamp,
                    stamp,
                    stamp,
                ),
            )
            con.execute(
                """UPDATE capture_channels SET pending_start=?,pending_end=?,repair_until=MAX(repair_until,?),planned_at=?,
                unrecoverable_seconds=unrecoverable_seconds+? WHERE station_id=? AND channel_id=?""",
                (
                    end if explicit and end < raw_end else None,
                    raw_end if explicit and end < raw_end else None,
                    end,
                    stamp,
                    max(0, start - raw_start),
                    row["station_id"],
                    row["channel_id"],
                ),
            )
            added += 1
        # Completed ledger rows have finite retention; failed/expired ranges remain visible for 30d.
        con.execute(
            "DELETE FROM capture_gaps WHERE status='filled' AND updated_at<?",
            (stamp - 7 * 86400,),
        )
        con.execute(
            "DELETE FROM capture_gaps WHERE status IN ('expired','unavailable') AND updated_at<?",
            (stamp - 30 * 86400,),
        )
    return added


def uncovered(requests, spans, tolerance=0.01):
    """Subtract only observed coverage. Never interpolate or zero-fill a hole."""
    result = list(requests)
    for a, b in sorted(spans):
        remaining = []
        for lo, hi in result:
            if b <= lo or a >= hi:
                remaining.append([lo, hi])
                continue
            if a - lo > tolerance:
                remaining.append([lo, min(hi, a)])
            if hi - b > tolerance:
                remaining.append([max(lo, b), hi])
        result = remaining
    return result
