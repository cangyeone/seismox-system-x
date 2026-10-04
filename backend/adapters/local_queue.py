"""Bounded durable single-host queue; independent of the catalog database."""

import asyncio
from pathlib import Path
import time
import uuid
from ..db import _connection


class LocalDelivery:
    def __init__(self, bus, row, token):
        self.bus, self.id, self.token = bus, row["id"], token
        self.data, self.attempts = bytes(row["body"]), row["attempts"] + 1

    async def ack(self):
        await asyncio.to_thread(self.bus.finish, self.id, self.token, None)

    async def retry(self, delay):
        await asyncio.to_thread(self.bus.finish, self.id, self.token, delay)

    async def discard(self):
        await self.ack()

    async def extend(self):
        await asyncio.to_thread(self.bus.extend, self.id, self.token)


class LocalMessageBus:
    connected = True

    def __init__(self, path, max_bytes=64 * 1024**2, lease_seconds=60):
        self.path, self.max_bytes, self.lease_seconds = (
            Path(path),
            max_bytes,
            lease_seconds,
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=FULL")
            con.executescript("""
            CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY,subject TEXT NOT NULL,body BLOB NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',created REAL NOT NULL,available REAL NOT NULL,
            token TEXT,lease REAL,attempts INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS ready ON messages(subject,status,available,created);
            CREATE TABLE IF NOT EXISTS consumers(subject TEXT PRIMARY KEY,name TEXT NOT NULL UNIQUE);
            """)

    def connection(self):
        return _connection(path=self.path, timeout=3)

    def _publish(self, subject, data, message_id):
        if len(data) > 262144:
            raise ValueError("Domain message exceeds 256 KiB")
        stamp = time.time()
        with self.connection() as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "DELETE FROM messages WHERE status='acked' AND available<?", (stamp,)
            )
            old = con.execute(
                "SELECT subject,body FROM messages WHERE id=?", (message_id,)
            ).fetchone()
            if old:
                if old["subject"] != subject or bytes(old["body"]) != data:
                    raise ValueError("Message ID reused with different content")
                return
            used = con.execute(
                "SELECT coalesce(sum(length(body)),0) FROM messages"
            ).fetchone()[0]
            if used + len(data) > self.max_bytes:
                raise BufferError("Local durable queue full; retain producer outbox")
            con.execute(
                "INSERT INTO messages(id,subject,body,created,available) VALUES (?,?,?,?,?)",
                (message_id, subject, data, stamp, stamp),
            )

    async def publish(self, subject, data, message_id):
        await asyncio.to_thread(self._publish, subject, data, message_id)

    def _receive(self, subject, consumer):
        stamp = time.time()
        with self.connection() as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "INSERT INTO consumers VALUES (?,?) ON CONFLICT(subject) DO NOTHING",
                (subject, consumer),
            )
            if (
                con.execute(
                    "SELECT name FROM consumers WHERE subject=?", (subject,)
                ).fetchone()[0]
                != consumer
            ):
                raise ValueError("Subject already owned by another logical consumer")
            row = con.execute(
                "SELECT * FROM messages WHERE subject=? AND ((status='pending' AND available<=?) OR (status='inflight' AND lease<=?)) ORDER BY created,id LIMIT 1",
                (subject, stamp, stamp),
            ).fetchone()
            if not row:
                return None
            token = uuid.uuid4().hex
            con.execute(
                "UPDATE messages SET status='inflight',token=?,lease=?,attempts=attempts+1 WHERE id=?",
                (token, stamp + self.lease_seconds, row["id"]),
            )
            return LocalDelivery(self, row, token)

    async def receive(self, subject, consumer):
        result = await asyncio.to_thread(self._receive, subject, consumer)
        if result is None:
            await asyncio.sleep(0.2)
        return result

    def finish(self, message_id, token, delay):
        stamp = time.time()
        with self.connection() as con:
            con.execute(
                "UPDATE messages SET status=?,available=?,token=NULL,lease=NULL WHERE id=? AND token=? AND status='inflight' AND lease>?",
                (
                    "acked" if delay is None else "pending",
                    stamp + (120 if delay is None else max(0, delay)),
                    message_id,
                    token,
                    stamp,
                ),
            )

    def extend(self, message_id, token):
        stamp = time.time()
        with self.connection() as con:
            changed = con.execute(
                "UPDATE messages SET lease=? WHERE id=? AND token=? AND status='inflight' AND lease>?",
                (stamp + self.lease_seconds, message_id, token, stamp),
            ).rowcount
            if changed != 1:
                raise RuntimeError("Delivery no longer owned")

    async def close(self):
        self.connected = False
