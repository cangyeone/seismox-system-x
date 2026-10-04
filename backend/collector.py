"""Standalone FDSN/SeedLink ingestion; bounded memory, disk limits, live telemetry."""

import argparse
import queue
import threading
import time
import os
import shutil
from datetime import datetime, timedelta, timezone
from .config import settings
from .db import init_db, rows, connect, state, now
from .sources import fetch_waveform
from .liveness import beat


def storage_guard():
    retention = (
        settings.waveform_retention_hours * 3600
        if settings.edge_enabled
        else settings.waveform_retention_days * 86400
    )
    cutoff = time.time() - retention
    root = settings.data_dir / "waveforms"
    root.mkdir(exist_ok=True)
    # Only expire collector cache; scientific run inputs remain immutable.
    for path in root.glob("*.mseed*"):
        if path.stat().st_mtime < cutoff:
            with connect() as db:
                db.execute("DELETE FROM waveform_files WHERE path=?", (str(path),))
                db.execute("DELETE FROM archive_offsets WHERE path=?", (str(path),))
            path.unlink(missing_ok=True)
    if shutil.disk_usage(settings.data_dir).free < 2 * 1024**3:
        raise RuntimeError("磁盘可用空间低于 2 GiB，暂停采集")
    used = sum(p.stat().st_size for p in settings.data_dir.rglob("*.mseed*"))
    if used >= settings.waveform_disk_limit_gb * 1024**3:
        raise RuntimeError("波形存储达到容量上限，采集暂停；请归档 run 数据或增加容量")


def telemetry(**extra):
    return state("collector", {"heartbeat": now(), **extra})


def poll(args):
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
            storage_guard()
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


def seedlink3(args):
    from obspy.clients.seedlink.easyseedlink import EasySeedLinkClient
    from obspy import Stream
    from .seedlink4 import subscriptions
    from .edge.archive import ArchiveBatch
    from .storage import problem as storage_problem

    shard = getattr(args, "shard", 0)
    packets = queue.Queue(maxsize=settings.queue_capacity)
    stats = {"received": 0, "dropped": 0, "errors": []}
    fatal = threading.Event()
    writer_state = {"started": None}

    def telemetry3(**extra):
        beat(
            f"collector-shard-{shard}",
            ttl=0 if fatal.is_set() else settings.collector_shard_timeout_seconds,
        )
        state(
            f"collector:shard:{shard}",
            {
                "heartbeat": now(),
                "pid": os.getpid(),
                "mode": "seedlink3",
                "shard": shard,
                **stats,
                **extra,
            },
        )

    def writer():
        while True:
            sid, trace, mapping = packets.get()
            writer_state["started"] = time.monotonic()
            try:
                # Preserve append boundaries even though this v3 adapter has no
                # portable durable sequence resume contract. Never overwrite v4 cursors.
                batch = ArchiveBatch(args.server, write_cursors=False)
                batch.add(sid, 0, Stream([trace]), mapping)
                batch.flush()
                stats["received"] += 1
            except Exception as exc:
                stats["errors"] = [type(exc).__name__]
                stats["dropped"] += 1 + packets.qsize()
                fatal.set()
                return
            finally:
                writer_state["started"] = None
                packets.task_done()

    threading.Thread(target=writer, daemon=True).start()
    backoff = 1
    while True:
        if fatal.is_set():
            raise RuntimeError("SeedLink v3 writer failed; restart this shard")
        issue = storage_problem()
        if issue:
            telemetry3(phase="paused", error=issue)
            time.sleep(2)
            continue
        stations = subscriptions(args)
        if not stations:
            telemetry3(subscribed=0)
            time.sleep(5)
            continue
        mapping = {}
        for station in stations:
            mapping.setdefault(
                station["network"] + "_" + station["station"], []
            ).append(station)

        class Client(EasySeedLinkClient):
            def on_data(self, trace):
                activity["last"] = time.monotonic()
                sid = trace.stats.network + "_" + trace.stats.station
                if any(
                    s["location"] == trace.stats.location
                    or (not settings.edge_enabled and not s["location"])
                    for s in mapping.get(sid, [])
                ):
                    try:
                        packets.put((sid, trace.copy(), mapping), timeout=1)
                    except queue.Full:
                        stats["dropped"] += 1
                        stats["errors"] = ["legacy_queue_overflow"]
                        fatal.set()
                        self.close()

        client = None
        finished = threading.Event()
        activity = {"last": time.monotonic()}
        try:
            telemetry3(phase="connecting", subscribed=len(stations))
            client = Client(args.server, autoconnect=False)
            client.conn.timeout = 15
            client.conn.netto = 15
            client.connect()
            for station in stations:
                client.select_stream(
                    station["network"],
                    station["station"],
                    (station["location"] or "??")
                    + station["channel"].replace("*", "?"),
                )
                telemetry3(phase="subscribing", subscribed=len(stations))

            def monitor():
                while not finished.wait(2):
                    if (
                        writer_state["started"]
                        and time.monotonic() - writer_state["started"]
                        > settings.collector_shard_timeout_seconds
                    ):
                        stats["errors"] = ["legacy_writer_stalled"]
                        fatal.set()
                    if (
                        time.monotonic() - activity["last"]
                        > settings.collector_shard_timeout_seconds
                    ):
                        stats["errors"] = ["legacy_input_stalled"]
                        fatal.set()
                    telemetry3(subscribed=len(stations), queue=packets.qsize())
                    current = subscriptions(args)
                    issue = storage_problem()
                    changed = [(s["id"], s["channel"]) for s in current] != [
                        (s["id"], s["channel"]) for s in stations
                    ]
                    if fatal.is_set() or issue or changed:
                        client.close()
                        return

            threading.Thread(target=monitor, daemon=True).start()
            client.run()
            backoff = 1
        except Exception as exc:
            telemetry3(error=type(exc).__name__, reconnect_in=backoff)
        finally:
            finished.set()
            if client:
                try:
                    client.close()
                except Exception:
                    pass
        if fatal.is_set():
            raise RuntimeError("SeedLink v3 writer failed; restart this shard")
        time.sleep(backoff)
        backoff = min(settings.collector_reconnect_max_seconds, backoff * 2)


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
        from .liveness import beat

        supervisor = ShardSupervisor(args)
        reported = 0.0
        try:
            while True:
                beat("collector", ttl=30)
                children = supervisor.tick()
                if time.monotonic() - reported >= 2:
                    statuses = []
                    for child in children:
                        item = state(f"collector:shard:{child['shard']}") or {}
                        statuses.append(
                            {
                                **(item if item.get("pid") == child["pid"] else {}),
                                **child,
                            }
                        )
                    telemetry(
                        mode="seedlink",
                        server=args.server,
                        shards=args.shards,
                        subscribed=len(rows("SELECT id FROM stations WHERE enabled=1")),
                        received=sum(s.get("received", 0) for s in statuses),
                        dropped=sum(s.get("dropped", 0) for s in statuses),
                        errors=[
                            str(s.get("error") or s.get("errors"))
                            for s in statuses
                            if s.get("error") or s.get("errors")
                        ],
                        shard_status=statuses,
                    )
                    reported = time.monotonic()
                time.sleep(0.5)
        finally:
            supervisor.close()
    else:
        poll(args)


if __name__ == "__main__":
    main()
