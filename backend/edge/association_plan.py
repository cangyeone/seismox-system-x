"""Fixed overlapping time slices with durable, transaction-fenced scheduling cursors."""

import hashlib
import json
import math
from ..config import settings
from ..db import connect, rows
from ..adapters.database import dialect
from .leases import fence


def plan(entries, configuration):
    from .realtime import regional_groups

    step = configuration["config"]["system"]["edge_interval_seconds"]
    width = configuration["config"]["system"]["edge_window_seconds"]
    if width <= step:
        raise ValueError("关联时间窗必须保留重叠区")
    with connect() as con:
        stamp = dialect(con).clock(con)
    cursors = {r["group_id"]: r for r in rows("SELECT * FROM association_cursors")}
    pending = []
    for ids in regional_groups([e["station"] for e in entries.values()]):
        group = hashlib.sha256(
            json.dumps([ids, configuration["revision"], step, width]).encode()
        ).hexdigest()[:32]
        cursor = cursors.get(group)
        if cursor and cursor["retry_after"] > stamp:
            continue
        watermark = min(
            entries[s]["buffer"].watermark / entries[s]["buffer"].spec.sample_rate
            + entries[s]["buffer"].spec.time_offset
            for s in ids
        )
        latest = math.floor(watermark / step) * step
        # A new group starts from a complete recent window. Existing cursors catch
        # up without jumping to wall-clock time after a scheduler outage.
        end = cursor["end_time"] + step if cursor else latest
        for _ in range(settings.association_slices_per_tick):
            if end > latest:
                break
            pending.append(
                {
                    "group_id": group,
                    "ids": ids,
                    "start": end - width,
                    "end": end,
                    "step": step,
                    "job_id": hashlib.sha256(
                        f"association:v1:{group}:{end:.6f}".encode()
                    ).hexdigest()[:32],
                }
            )
            end += step
    # Oldest work first, one bounded global budget across all regions.
    return sorted(pending, key=lambda r: (r["end"], r["group_id"]))[
        : settings.association_slices_per_tick
    ]


def advance(con, item, claims=None):
    if claims is not None:
        fence(con, "association", {0: claims[0]})
    previous = con.execute(
        "SELECT end_time FROM association_cursors WHERE group_id=?", (item["group_id"],)
    ).fetchone()
    if previous and previous["end_time"] < item["end"] - item["step"]:
        raise ValueError("拒绝越过尚未提交的关联时间片")
    con.execute(
        "INSERT INTO association_cursors(group_id,end_time,updated_at) VALUES (?,?,?) ON CONFLICT(group_id) DO UPDATE SET end_time=excluded.end_time,updated_at=excluded.updated_at,retry_after=0,attempts=0,error=NULL WHERE association_cursors.end_time<=excluded.end_time",
        (item["group_id"], item["end"], dialect(con).clock(con)),
    )


def failed(item, reason, claims=None):
    with connect() as con:
        if claims is not None:
            fence(con, "association", {0: claims[0]})
        stamp = dialect(con).clock(con)
        con.execute(
            "INSERT INTO association_cursors(group_id,end_time,updated_at,retry_after,attempts,error) VALUES (?,?,?,?,1,?) ON CONFLICT(group_id) DO UPDATE SET updated_at=excluded.updated_at,retry_after=excluded.retry_after,attempts=association_cursors.attempts+1,error=excluded.error",
            (item["group_id"], item["end"] - item["step"], stamp, stamp + 30, reason),
        )
