"""Loopback-only metrics exporter. A failed dependency remains a measurable zero."""

import json
import shutil
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import httpx
from prometheus_client import (
    CollectorRegistry,
    Gauge,
    generate_latest,
    CONTENT_TYPE_LATEST,
)
from .config import settings
from . import db, capture_store
from .liveness import read, expired, beat


def metrics():
    registry = CollectorRegistry()

    def gauge(name, value, labels=None):
        if value is None:
            return
        labels = labels or {}
        key = (name, tuple(labels))
        metric = created.get(key)
        if not metric:
            metric = created[key] = Gauge(
                "seismicx_" + name, name, list(labels), registry=registry
            )
        if labels:
            metric = metric.labels(**labels)
        metric.set(value)

    created = {}
    gauge("disk_free_bytes", shutil.disk_usage(settings.data_dir).free)
    try:
        from .storage_policy import read as storage_policy

        policy = storage_policy()
        gauge(
            "storage_local_low_space",
            int(
                shutil.disk_usage(settings.data_dir).free
                < policy.local_warning_gb * 1024**3
            ),
        )
        local = capture_store.state("storage:local") or {}
        archive = capture_store.state("storage:external") or {}
        gauge("storage_local_bytes", local.get("used_bytes"))
        gauge("storage_local_blocked", int(bool(local.get("error"))))
        gauge(
            "archive_unarchived_expired_files_total",
            local.get("unarchived_expired_files", 0),
        )
        gauge(
            "archive_last_unarchived_expiry", local.get("last_unarchived_expiry") or 0
        )
        gauge("archive_enabled", int(policy.external_enabled))
        if policy.external_enabled:
            fresh = time.time() - archive.get("checked_at", 0) < 180
            gauge(
                "archive_available",
                int(fresh and archive.get("state") in ("ready", "warning")),
            )
            gauge("archive_low_space", int(bool(archive.get("low_space"))))
            gauge("archive_free_bytes", archive.get("free_bytes"))
            gauge("archive_used_bytes", archive.get("used_bytes"))
            gauge("archive_pending_files", archive.get("pending_files"))
    except Exception:
        gauge("storage_policy_readable", 0)
    from .processes import application_commands

    for name in [*application_commands("python"), "watchdog", "guardian"]:
        lease = read(name)
        gauge(
            "service_healthy",
            int(not expired(lease, (lease or {}).get("pid"))),
            {"service": name},
        )
        if name.startswith("bus-"):
            gauge(
                "bus_connected",
                int(bool(lease and lease.get("connected") and not lease.get("error"))),
                {"service": name},
            )
    for shard in range(settings.seedlink_shards):
        lease = read(f"collector-shard-{shard}")
        gauge(
            "shard_healthy",
            int(not expired(lease, (lease or {}).get("pid"))),
            {"shard": str(shard)},
        )
    try:
        with db.connect(timeout=2) as con:
            con.execute("SELECT 1")
            gauge("database_up", 1)
            for row in con.execute(
                "SELECT lane,status,count(*) AS n FROM presentation_tasks GROUP BY lane,status"
            ):
                gauge(
                    "queue_depth",
                    row["n"],
                    {"queue": row["lane"], "status": row["status"]},
                )
            for row in con.execute(
                "SELECT status,count(*) AS n FROM jobs WHERE status IN ('queued','running') GROUP BY status"
            ):
                gauge(
                    "queue_depth",
                    row["n"],
                    {"queue": "scientific", "status": row["status"]},
                )
            gauge(
                "dead_letters",
                con.execute("SELECT count(*) FROM message_failures").fetchone()[0],
            )
            from .adapters.database import dialect

            stamp = dialect(con).clock(con)
            gauge(
                "worker_leases_active",
                con.execute(
                    "SELECT count(*) FROM job_claims c JOIN jobs j ON j.id=c.job_id WHERE j.status='running' AND c.expires_at>?",
                    (stamp,),
                ).fetchone()[0],
            )
            gauge(
                "worker_leases_expired",
                con.execute(
                    "SELECT count(*) FROM job_claims c JOIN jobs j ON j.id=c.job_id WHERE j.status='running' AND c.expires_at<=?",
                    (stamp,),
                ).fetchone()[0],
            )
            from .edge.cluster_status import snapshot as cluster_snapshot

            cluster = cluster_snapshot()
            for domain in cluster["domains"]:
                gauge(
                    "stream_unassigned_partitions",
                    domain["unassigned_partitions"] if settings.edge_enabled else 0,
                    {"role": domain["kind"]},
                )
            for node in cluster["nodes"]:
                labels = {"role": node["kind"], "node": node["node"]}
                gauge("stream_node_live", int(node["live"]), labels)
                gauge("stream_owned_partitions", node["owned_partitions"], labels)
                for metric in (
                    "over_capacity",
                    "backlog_windows",
                    "active_stations",
                    "error_stations",
                ):
                    gauge(
                        "stream_" + metric,
                        node["report"].get(metric, 0) if node["live"] else 0,
                        labels,
                    )
            gauge("association_retrying_groups", cluster["association_retrying_groups"])
            row = con.execute(
                "SELECT value FROM state WHERE key=?",
                (
                    "edge:" + settings.node_id
                    if settings.stream_cluster_enabled
                    else "edge",
                ),
            ).fetchone()
            edge = json.loads(row[0]) if row else {}
            for name, key in [
                ("detection_cycle_seconds", "cycle_seconds"),
                ("input_lag_seconds", "input_lag_p95_seconds"),
                ("detected_stations", "processed_stations"),
                ("picking_active_stations", "active_stations"),
                ("picking_waiting_stations", "waiting_stations"),
                ("picking_windows", "windows"),
                ("picking_backlog_windows", "backlog_windows"),
                ("picking_pending_candidates", "pending_picks"),
                ("picking_buffer_bytes", "buffer_bytes"),
                ("picking_discarded_on_gap", "discarded_on_gap"),
            ]:
                gauge(name, edge.get(key))
            if edge.get("heartbeat"):
                gauge(
                    "detection_age_seconds",
                    time.time()
                    - datetime.fromisoformat(
                        edge["heartbeat"].replace("Z", "+00:00")
                    ).timestamp(),
                )
            if settings.database_url:
                archive = con.execute(
                    "SELECT archived_count,failed_count,last_archived_time,last_failed_time FROM pg_stat_archiver"
                ).fetchone()
                gauge("wal_archive_failures_total", archive["failed_count"])
                gauge(
                    "wal_archive_healthy",
                    int(
                        not archive["last_failed_time"]
                        or bool(
                            archive["last_archived_time"]
                            and archive["last_archived_time"]
                            > archive["last_failed_time"]
                        )
                    ),
                )
                gauge(
                    "wal_archive_age_seconds",
                    time.time() - archive["last_archived_time"].timestamp()
                    if archive["last_archived_time"]
                    else 1e9,
                )
    except Exception:
        gauge("database_up", 0)
    for store, label in [(db, "catalog"), (capture_store, "capture")]:
        try:
            with store.connect(timeout=1) as con:
                row = con.execute(
                    "SELECT count(*) AS n,MIN(created_at) AS oldest FROM outbox WHERE published_at IS NULL"
                ).fetchone()
                gauge("outbox_pending", row["n"], {"store": label})
                gauge(
                    "outbox_age_seconds",
                    time.time()
                    - datetime.fromisoformat(
                        row["oldest"].replace("Z", "+00:00")
                    ).timestamp()
                    if row["oldest"]
                    else 0,
                    {"store": label},
                )
                if label == "capture":
                    if settings.backfill_enabled:
                        for value in con.execute(
                            "SELECT status,count(*) AS n,MIN(created_at) AS oldest,SUM(until_time-since_time) AS seconds FROM capture_gaps GROUP BY status"
                        ):
                            gauge(
                                "backfill_jobs", value["n"], {"status": value["status"]}
                            )
                            if value["status"] in ("queued", "retry", "running"):
                                gauge(
                                    "backfill_oldest_seconds",
                                    max(0, time.time() - value["oldest"]),
                                    {"status": value["status"]},
                                )
                        gauge(
                            "backfill_unrecoverable_seconds",
                            con.execute(
                                "SELECT coalesce(sum(unrecoverable_seconds),0) FROM capture_channels"
                            ).fetchone()[0],
                        )
                    stale = 0
                    for station in con.execute(
                        "SELECT id,last_received FROM stations WHERE enabled=1"
                    ):
                        lag = (
                            time.time()
                            - datetime.fromisoformat(
                                station["last_received"].replace("Z", "+00:00")
                            ).timestamp()
                            if station["last_received"]
                            else 1e9
                        )
                        gauge(
                            "station_missing_seconds",
                            max(0, lag),
                            {"station": station["id"]},
                        )
                        stale += lag > 180
                    gauge("stations_missing", stale)
        except Exception:
            gauge("outbox_readable", 0, {"store": label})
    for filename, key in [
        ("backup-status.json", "backup"),
        ("restore-status.json", "restore"),
        ("offsite-status.json", "offsite"),
    ]:
        try:
            value = json.loads((settings.data_dir / filename).read_text())
            gauge(key + "_last_success_timestamp", value.get("last_success", 0))
            gauge(key + "_successful", int(value.get("ok", False)))
        except (OSError, ValueError):
            gauge(key + "_last_success_timestamp", 0)
            gauge(key + "_successful", 0)
    from .message_bus import backend_name

    if backend_name() == "jetstream":
        try:
            with httpx.Client(timeout=2, trust_env=False) as client:
                reply = client.get(
                    "http://127.0.0.1:8222/jsz?streams=true&consumers=true"
                )
                reply.raise_for_status()
                data = reply.json()
            gauge("nats_up", 1)
            for account in data.get("account_details", []):
                for stream in account.get("stream_detail", []):
                    for consumer in stream.get("consumer_detail", []):
                        labels = {"consumer": consumer["name"]}
                        gauge(
                            "consumer_pending", consumer.get("num_pending", 0), labels
                        )
                        gauge(
                            "consumer_unacked",
                            consumer.get("num_ack_pending", 0),
                            labels,
                        )
        except Exception:
            gauge("nats_up", 0)
    try:
        recovery = json.loads((settings.data_dir / "watchdog-state.json").read_text())
        for name, value in recovery.get("services", {}).items():
            if isinstance(value, dict):
                gauge(
                    "recovery_attempts",
                    value.get("restart_count", 0),
                    {"service": name},
                )
    except (OSError, ValueError):
        pass
    return generate_latest(registry)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        body = metrics()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPE_LATEST)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        beat("metrics", ttl=60)

    def log_message(self, *args):
        pass


def main():
    from .service_runtime import service_lock

    with service_lock("metrics"):
        beat("metrics", ttl=60)
        ThreadingHTTPServer(
            ("127.0.0.1", settings.metrics_port), Handler
        ).serve_forever()


if __name__ == "__main__":
    main()
