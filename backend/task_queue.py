"""Bounded durable queues for idempotent presentation tasks, not scientific jobs.

Producers only need SQLite. Each lane consumer owns an OS file lock; only that owner may recover
its own abandoned claims after a process restart.
"""

import asyncio
import json
import sqlite3
import time
import uuid
from .db import transaction_lock, connect, now


class DurableQueue:
    def __init__(self, lane, maxsize):
        self.lane, self.maxsize = lane, maxsize
        self.current = None
        self.claimed_at = None
        self.claim_started_at = None

    def stalled(self, limit, stamp=None):
        since = (
            self.claimed_at if self.claimed_at is not None else self.claim_started_at
        )
        return (
            since is not None
            and (time.monotonic() if stamp is None else stamp) - since > limit
        )

    def qsize(self):
        with connect(timeout=0.25) as db:
            return db.execute(
                "SELECT count(*) FROM presentation_tasks WHERE lane=?", (self.lane,)
            ).fetchone()[0]

    def full(self):
        return self.qsize() >= self.maxsize

    def pending(self, key):
        with connect(timeout=0.25) as db:
            return (
                db.execute(
                    "SELECT 1 FROM presentation_tasks WHERE task_key=? AND lane=?",
                    (key, self.lane),
                ).fetchone()
                is not None
            )

    def put_nowait(self, item):
        key, payload = item[0], json.dumps(item, ensure_ascii=False)
        if len(payload.encode()) > 65536:
            raise ValueError("后台资料任务超过 64 KB")
        with connect(timeout=0.25) as db:
            transaction_lock(db, "task_queue")
            if db.execute(
                "SELECT 1 FROM presentation_tasks WHERE task_key=?", (key,)
            ).fetchone():
                return
            count = db.execute(
                "SELECT count(*) FROM presentation_tasks WHERE lane=?", (self.lane,)
            ).fetchone()[0]
            if count >= self.maxsize:
                raise asyncio.QueueFull
            db.execute(
                "INSERT INTO presentation_tasks(task_key,lane,payload,created_at,updated_at) VALUES (?,?,?,?,?)",
                (key, self.lane, payload, now(), now()),
            )

    def claim(self):
        # Empty queues are readers only. They must not contend with waveform
        # checkpoints and manual edits for SQLite's single writer slot.
        with connect(timeout=0.25) as db:
            available = db.execute(
                "SELECT 1 FROM presentation_tasks WHERE lane=? AND status='queued' LIMIT 1",
                (self.lane,),
            ).fetchone()
        if not available:
            return None
        with connect(timeout=0.25) as db:
            transaction_lock(db, "task_queue")
            row = db.execute(
                "SELECT task_key,payload FROM presentation_tasks WHERE lane=? AND status='queued' ORDER BY created_at,task_key LIMIT 1",
                (self.lane,),
            ).fetchone()
            if not row:
                return None
            token = uuid.uuid4().hex
            db.execute(
                "UPDATE presentation_tasks SET status='running',token=?,attempts=attempts+1,updated_at=? WHERE task_key=?",
                (token, now(), row[0]),
            )
        self.current = (row[0], token)
        self.claimed_at = time.monotonic()
        return json.loads(row[1])

    async def get(self):
        while True:
            self.claim_started_at = time.monotonic()
            claiming = asyncio.create_task(asyncio.to_thread(self.claim))
            try:
                item = await asyncio.shield(claiming)
                if item is not None:
                    return item
            except asyncio.CancelledError:
                # A thread may commit just as its caller is cancelled. Wait for
                # the bounded claim, then release it so shutdown cannot strand it.
                await asyncio.gather(claiming, return_exceptions=True)
                await asyncio.to_thread(self.release)
                raise
            except sqlite3.OperationalError as exc:
                # Only transient writer contention is retried. Schema/disk faults
                # escape to process supervision instead of being silently hidden.
                if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in (
                    sqlite3.SQLITE_BUSY,
                    sqlite3.SQLITE_LOCKED,
                ):
                    raise
            finally:
                self.claim_started_at = None
            await asyncio.sleep(0.2)

    def task_done(self):
        if self.current:
            with connect() as db:
                db.execute(
                    "DELETE FROM presentation_tasks WHERE task_key=? AND token=?",
                    self.current,
                )
            self.current = None
            self.claimed_at = None

    def release(self):
        if self.current:
            with connect() as db:
                db.execute(
                    "UPDATE presentation_tasks SET status='queued',token=NULL,updated_at=? WHERE task_key=? AND token=?",
                    (now(), *self.current),
                )
            self.current = None
            self.claimed_at = None

    async def join(self):
        while self.qsize():
            await asyncio.sleep(0.02)


def recover(lanes=("briefs", "waves", "reports")):
    """Called while holding every selected lane lock; never reclaim another lane."""
    marks = ",".join("?" for _ in lanes)
    with connect() as db:
        transaction_lock(db, "task_queue")
        for row in db.execute(
            f"SELECT task_key,lane FROM presentation_tasks WHERE lane IN ({marks}) AND status='running' AND attempts>=3",
            lanes,
        ).fetchall():
            payload = {
                "status": "failed" if row[1] == "reports" else "unavailable",
                "message": "任务多次中断，请稍后重试",
                "error": "后台资料任务多次中断",
                "retry_at": time.time() + 300,
                "waves": [],
                "errors": [],
            }
            db.execute(
                "INSERT INTO broadcast_cache VALUES (?,?,?) ON CONFLICT(cache_key) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at",
                (row[0], json.dumps(payload, ensure_ascii=False), now()),
            )
            db.execute("DELETE FROM presentation_tasks WHERE task_key=?", (row[0],))
        db.execute(
            f"UPDATE presentation_tasks SET status='queued',token=NULL,updated_at=? WHERE lane IN ({marks}) AND status='running'",
            (now(), *lanes),
        )
