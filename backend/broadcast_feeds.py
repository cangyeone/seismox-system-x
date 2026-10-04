"""Independent public bulletin polling and durable, restart-safe notifications."""

from .broadcast_feed_store import (
    epoch as epoch,
    same_event as same_event,
    observe_events as observe_events,
    presentation_events as presentation_events,
    feed as feed,
)
from .geography import distance as distance


import asyncio
import json
import math
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from .db import connect, one, state, now
from .sources import get, sync_catalog
from .config import settings

CENC_URL = "https://www.ceic.ac.cn/data/data.json"


def cenc_record(item):
    # The official page explicitly labels time as Beijing time, not UTC.
    origin = datetime.strptime(item["time"], "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=timezone(timedelta(hours=8))
    )
    lat, lon, depth, mag = [
        float(item[k]) for k in ("latitude", "longitude", "depth", "magnitude")
    ]
    if not all(math.isfinite(v) for v in (lat, lon, depth, mag)) or not (
        -90 <= lat <= 90
        and -180 <= lon <= 180
        and -10 <= depth <= 800
        and -3 <= mag <= 10
    ):
        raise ValueError("CENC coordinate or magnitude outside range")
    return {
        "id": "cenc:" + str(item["id"])[:100],
        "origin_time": origin.astimezone(timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "latitude": lat,
        "longitude": lon,
        "depth_km": depth,
        "magnitude": mag,
        "magnitude_type": "M",
        "place": str(item["location"])[:300],
        "source": "CENC",
        "status": "external",
        "method": "中国地震台网公开目录",
        "provenance": json.dumps(
            {
                "url": "https://www.ceic.ac.cn/",
                "feed": CENC_URL,
                "original_time_beijing": item["time"],
                "original_id": item["id"],
                "magnitude_scale": "not specified in feed",
            },
            ensure_ascii=False,
        ),
        "updated_at": now(),
    }


def sync_cenc():
    payload = get(CENC_URL, timeout=15).json()
    if not isinstance(payload, list) or not payload:
        raise ValueError("中国地震台网目录格式无效或为空")
    records, skipped = [], 0
    for item in payload[:3000]:
        try:
            records.append(cenc_record(item))
        except (KeyError, TypeError, ValueError):
            skipped += 1
    if not records:
        raise ValueError("中国地震台网目录未包含可解析事件")
    with connect() as db:
        for record in records:
            fields = list(record)
            changes = [
                f"{k}=excluded.{k}"
                for k in fields
                if k not in ("id", "source", "status", "method")
            ]
            db.execute(
                f"INSERT INTO events({','.join(fields)}) VALUES ({','.join('?' for _ in fields)}) ON CONFLICT(id) DO UPDATE SET {','.join(changes)} WHERE events.status='external' AND events.version=1",
                list(record.values()),
            )
    return {
        "count": len(records),
        "skipped": skipped,
        "fetched_at": now(),
        "latest_origin": max(r["origin_time"] for r in records),
        "source": "中国地震台网",
        "url": "https://www.ceic.ac.cn/",
    }


def sync_bulletins():
    def run(name, fn):
        try:
            result = {"ok": True, **fn()}
        except Exception as exc:
            old = state("source:" + name) or {}
            result = {
                **old,
                "ok": False,
                "error": str(exc)[:200],
                "attempted_at": now(),
            }
        state("source:" + name, result)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(
            pool.map(
                lambda pair: run(*pair),
                [("catalog", sync_catalog), ("cenc", sync_cenc)],
            )
        )
    observe_events()


async def run_feeds():
    # Existing events are baseline even after service restart; durable notices survive.
    first_start = not one("SELECT event_id FROM broadcast_seen LIMIT 1")
    await asyncio.to_thread(observe_events, first_start)
    while True:
        from .runtime_settings import refresh

        refresh()
        try:
            await asyncio.to_thread(sync_bulletins)
        except Exception as exc:
            state("broadcast:feed_error", {"error": str(exc)[:200], "at": now()})
        # Also inspect locally detected events every 3 seconds between public polls.
        for _ in range(max(10, settings.catalog_poll_seconds // 3)):
            await asyncio.sleep(3)
            await asyncio.to_thread(observe_events)
