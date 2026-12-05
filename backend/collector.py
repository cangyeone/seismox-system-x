"""Standalone FDSN/SeedLink ingestion; bounded memory, disk limits, live telemetry."""

import argparse
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from .config import settings
from .capture_store import init_db, rows, connect, telemetry as publish_telemetry
from .db import now
from .liveness import beat
from .storage_state import problem as storage_problem


def telemetry(**extra):
    return publish_telemetry("collector", {"heartbeat": now(), **extra})


def poll(args):
    from .sources import fetch_waveform
    from concurrent.futures import ThreadPoolExecutor, as_completed

    while True:
        beat("collector", ttl=max(90, args.interval + 30))
        end = datetime.now(timezone.utc) - timedelta(seconds=args.delay)
        start = end - timedelta(seconds=args.window)
        stations = rows("SELECT * FROM stations WHERE enabled=1")
        received = 0
        errors = []
        successful = []
        try:
            issue = storage_problem()
            if issue:
                raise RuntimeError(issue)
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                pending = {
                    pool.submit(
                        fetch_waveform,
                        s,
                        start.isoformat(),
                        end.isoformat(),
                        None,
                        True,
                    ): s
                    for s in stations
                }
                for future in as_completed(pending):
                    beat("collector", ttl=90)
                    s = pending[future]
                    try:
                        future.result()
                        received += 1
                        successful.append(s)
                    except Exception as exc:
                        errors.append({"station": s["id"], "error": str(exc)[:180]})
                        with connect() as db:
                            db.execute(
                                "UPDATE stations SET error=? WHERE id=?",
                                (str(exc)[:300], s["id"]),
                            )
            if args.auto_catalog and len(successful) >= 3:
                from .jobs import enqueue

                # Explicit regional partitioning; arrays near a tile boundary should
                # be deployed as reviewed station shards, not claimed complete globally.
                groups = {}
                for s in successful:
                    key = (
                        int((s["latitude"] + 90) // 5),
                        int((s["longitude"] + 180) // 5),
                    )
                    groups.setdefault(key, []).append(s["id"])
                for ids in groups.values():
                    if len(ids) >= 3:
                        enqueue(
                            "detect",
                            {
                                "start": start.isoformat(),
                                "end": end.isoformat(),
                                "station_ids": ids[:32],
                                **({"vp": args.vp} if args.vp is not None else {}),
                                **({"vs": args.vs} if args.vs is not None else {}),
                            },
                        )
            telemetry(
                mode="fdsn",
                subscribed=len(stations),
                received=received,
                errors=errors[:20],
                auto_catalog=args.auto_catalog,
            )
        except Exception as exc:
            telemetry(mode="fdsn", error=str(exc))
        beat("collector", ttl=args.interval + 30)
        time.sleep(args.interval)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["fdsn", "seedlink"], default="fdsn")
    parser.add_argument("--server", default=settings.seedlink_server)
    parser.add_argument("--shards", type=int, default=settings.seedlink_shards)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--window", type=int, default=300)
    parser.add_argument("--delay", type=int, default=60)
    parser.add_argument("--auto-catalog", action="store_true")
    parser.add_argument(
        "--vp", type=float, help="Override the administrator Vp for this collector"
    )
    parser.add_argument(
        "--vs", type=float, help="Override the administrator Vs for this collector"
    )
    args = parser.parse_args()
    if (
        not 1 <= args.shards <= 8
        or not 1 <= args.workers <= 32
        or not 1 <= args.window <= 1800
        or args.interval < 5
        or args.delay < 0
    ):
        parser.error("workers 1–32, window 1–1800, interval ≥5, delay ≥0")
    init_db()
    from .service_runtime import service_lock

    with service_lock("collector"):
        run_collector(args)


def run_collector(args):
    if args.mode == "seedlink":
        from .collector_shards import ShardSupervisor

        supervisor = ShardSupervisor(args)
        reported = 0.0
        try:
            while True:
                beat("collector", ttl=30)
                children = supervisor.tick()
                if time.monotonic() - reported >= 2:
                    reported = time.monotonic()
                    report_shards(args, children)
                time.sleep(0.5)
        finally:
            supervisor.close()
    else:
        poll(args)


def report_shards(args, children):
    try:
        with connect(timeout=0.2) as db:
            states = {
                item["key"]: json.loads(item["value"])
                for item in db.execute(
                    "SELECT key,value FROM state WHERE key LIKE 'collector:shard:%'"
                ).fetchall()
            }
            subscribed = db.execute("SELECT count(*) FROM stations WHERE enabled=1").fetchone()[0]
    except sqlite3.OperationalError as exc:
        if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            # Status reporting is optional. Keep all live transport sessions running.
            return
        raise

    statuses = []
    for child in children:
        item = states.get(f"collector:shard:{child['shard']}", {})
        statuses.append({**(item if item.get("pid") == child["pid"] else {}), **child})
    telemetry(
        mode="seedlink",
        server=args.server,
        shards=args.shards,
        subscribed=subscribed,
        received=sum(s.get("received", 0) for s in statuses),
        dropped=sum(s.get("dropped", 0) for s in statuses),
        errors=[
            str(s.get("error") or s.get("errors"))
            for s in statuses
            if s.get("error") or s.get("errors")
        ],
        shard_status=statuses,
    )


if __name__ == "__main__":
    main()
