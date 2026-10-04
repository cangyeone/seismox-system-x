"""Bounded legacy SeedLink adapter; one shard owns its connection and archive writer."""

import os
import queue
import threading
import time
from .config import settings
from .capture_store import state
from .db import now
from .liveness import beat


def run(args):
    from obspy.clients.seedlink.easyseedlink import EasySeedLinkClient
    from obspy import Stream
    from .subscriptions import subscriptions
    from .edge.archive import ArchiveBatch
    from .storage_state import problem as storage_problem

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
