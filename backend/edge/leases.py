"""Shared partition ownership; model work never holds a database transaction."""

import hashlib
import json
import logging
import math
import re
import threading
import time
import uuid
from contextlib import contextmanager
from ..adapters.database import dialect
from ..config import settings
from ..db import connect, transaction_lock
from ..job_leases import LeaseLost


def partition(station_id, count):
    return (
        int.from_bytes(hashlib.sha256(station_id.encode()).digest()[:8], "big") % count
    )


def assignments(nodes, count):
    # Weighted rendezvous: a new node moves only partitions it wins.
    result = {}
    for p in range(count):

        def score(node):
            n = int.from_bytes(
                hashlib.sha256(f"{p}:{node['owner']}".encode()).digest()[:8], "big"
            )
            return -math.log((n + 1) / (2**64 + 1)) / node["weight"]

        result[p] = min(nodes, key=lambda n: (score(n), n["owner"]))["owner"]
    return result


def storage_identity():
    if settings.stream_cluster_enabled:
        if not settings.database_url or settings.object_backend != "s3":
            raise ValueError(
                "多机模式需要共享 PostgreSQL 和 S3 对象存储；不能跨机器使用本地波形路径"
            )
        if not settings.object_bucket:
            raise ValueError("多机模式必须配置对象存储 bucket")
        identity = [
            "s3",
            settings.object_endpoint,
            settings.object_region,
            settings.object_bucket,
        ]
    else:
        identity = ["local", settings.node_id, str(settings.data_dir.resolve())]
    from ..algorithm_contract import MODEL_SHA256

    return hashlib.sha256(
        json.dumps(["stream-v1", MODEL_SHA256, identity]).encode()
    ).hexdigest()


def fence(con, kind, claims):
    backend = dialect(con)
    if not backend.distributed:
        backend.lock(con, "stream-fence")
    for p, token in sorted(claims.items()):
        row = con.execute(
            "SELECT token,expires_at FROM stream_leases WHERE kind=? AND partition_id=?"
            + (" FOR UPDATE" if backend.distributed else ""),
            (kind, p),
        ).fetchone()
        if not row or row["token"] != token or row["expires_at"] <= backend.clock(con):
            raise LeaseLost("实时分片租约已失效，拒绝提交旧节点结果")


class PartitionLeases:
    def __init__(self, kind, *, owner=None, count=None):
        if kind not in {"picking", "association"}:
            raise ValueError("Unknown streaming role")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", settings.node_id):
            raise ValueError("node_id 必须是唯一且稳定的字母、数字、横线或下划线标识")
        self.kind = kind
        self.owner = owner or settings.node_id + ":" + kind
        self.count = count or (settings.stream_partitions if kind == "picking" else 1)
        self.storage = storage_identity()
        self.session = uuid.uuid4().hex
        self.weight = settings.stream_node_weight if kind == "picking" else 1
        self.ttl = settings.stream_lease_seconds
        self.claims = {}
        self.report = {}
        self.error = None
        self.guard = threading.RLock()
        self.stop = threading.Event()
        self.thread = None
        self.progress = time.monotonic()

    def touch(self, report=None):
        with self.guard:
            self.progress = time.monotonic()
            if report is not None:
                # Do not copy station data, paths, or arbitrary exception text to the registry.
                names = {
                    "active_stations",
                    "assigned_stations",
                    "over_capacity",
                    "backlog_windows",
                    "windows",
                    "cycle_seconds",
                    "picks",
                    "jobs",
                    "pending_slices",
                    "waiting_stations",
                    "error_stations",
                }
                self.report = {k: v for k, v in report.items() if k in names}

    def snapshot(self):
        with self.guard:
            return dict(self.claims)

    def sync(self):
        with connect(timeout=5) as con:
            transaction_lock(con, "stream-domain:" + self.kind)
            stamp = dialect(con).clock(con)
            domain = con.execute(
                "SELECT * FROM stream_domains WHERE kind=?", (self.kind,)
            ).fetchone()
            if domain and (
                domain["partitions"] != self.count
                or domain["storage_identity"] != self.storage
            ):
                live = con.execute(
                    "SELECT 1 FROM stream_nodes WHERE kind=? AND expires_at>? LIMIT 1",
                    (self.kind, stamp),
                ).fetchone()
                held = con.execute(
                    "SELECT 1 FROM stream_leases WHERE kind=? AND expires_at>? LIMIT 1",
                    (self.kind, stamp),
                ).fetchone()
                if live or held:
                    raise ValueError(
                        "实时节点拓扑不一致；切换存储或分片数前须停机并等待旧租约到期"
                    )
                con.execute("DELETE FROM stream_leases WHERE kind=?", (self.kind,))
                con.execute("DELETE FROM stream_nodes WHERE kind=?", (self.kind,))
            con.execute(
                "INSERT INTO stream_domains VALUES (?,?,?) ON CONFLICT(kind) DO UPDATE SET partitions=excluded.partitions,storage_identity=excluded.storage_identity",
                (self.kind, self.count, self.storage),
            )
            old = con.execute(
                "SELECT session,expires_at FROM stream_nodes WHERE kind=? AND owner=?",
                (self.kind, self.owner),
            ).fetchone()
            if old and old["session"] != self.session and old["expires_at"] > stamp:
                raise LeaseLost("重复节点标识或旧进程租约尚未到期")
            with self.guard:
                report = json.dumps(self.report)
            con.execute(
                "INSERT INTO stream_nodes VALUES (?,?,?,?,?,?) ON CONFLICT(kind,owner) DO UPDATE SET session=excluded.session,weight=excluded.weight,expires_at=excluded.expires_at,report=excluded.report",
                (
                    self.kind,
                    self.owner,
                    self.session,
                    self.weight,
                    stamp + self.ttl,
                    report,
                ),
            )
            nodes = con.execute(
                "SELECT owner,weight FROM stream_nodes WHERE kind=? AND expires_at>? ORDER BY owner",
                (self.kind, stamp),
            ).fetchall()
            desired = {
                p
                for p, owner in assignments(nodes, self.count).items()
                if owner == self.owner
            }
            held = {
                r["partition_id"]: r
                for r in con.execute(
                    "SELECT * FROM stream_leases WHERE kind=? ORDER BY partition_id",
                    (self.kind,),
                ).fetchall()
            }
            acquired, changes = {}, []
            for p in range(self.count):
                old = held.get(p)
                ours = old and old["owner"] == self.session
                if p not in desired:
                    if ours:
                        changes.append(
                            (self.kind, p, self.session, old["token"], stamp)
                        )
                    continue
                if old and not ours and old["expires_at"] > stamp:
                    continue
                token = (
                    old["token"]
                    if ours and old["expires_at"] > stamp
                    else uuid.uuid4().hex
                )
                changes.append((self.kind, p, self.session, token, stamp + self.ttl))
                acquired[p] = token
            # One pipelined batch on PostgreSQL, preserving ascending row-lock order.
            con.executemany(
                "INSERT INTO stream_leases VALUES (?,?,?,?,?) ON CONFLICT(kind,partition_id) DO UPDATE SET owner=excluded.owner,token=excluded.token,expires_at=excluded.expires_at",
                changes,
            )
        with self.guard:
            self.claims = acquired
            self.error = None
        return acquired

    def start(self):
        self.sync()
        self.thread = threading.Thread(target=self._renew, daemon=True)
        self.thread.start()
        return self

    def _renew(self):
        while not self.stop.wait(min(10, self.ttl / 3)):
            with self.guard:
                stalled = (
                    time.monotonic() - self.progress
                    > settings.edge_cycle_timeout_seconds
                )
            if stalled:
                with self.guard:
                    self.claims = {}
                    self.error = "processing-stalled"
                return  # A heartbeat thread must not keep a hung GPU's work forever.
            try:
                self.sync()
            except Exception as exc:
                with self.guard:
                    self.error = type(exc).__name__
                    self.claims = {}
                logging.warning(
                    "Streaming ownership unavailable: %s", type(exc).__name__
                )

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=10)
        try:
            with connect(timeout=3) as con:
                transaction_lock(con, "stream-domain:" + self.kind)
                con.execute(
                    "UPDATE stream_nodes SET expires_at=0 WHERE kind=? AND owner=? AND session=?",
                    (self.kind, self.owner, self.session),
                )
                con.execute(
                    "UPDATE stream_leases SET expires_at=0 WHERE kind=? AND owner=?",
                    (self.kind, self.session),
                )
        except Exception:
            logging.warning("Streaming shutdown relies on lease expiry")

    @contextmanager
    def running(self):
        try:
            self.start()
            yield self
        finally:
            self.close()
