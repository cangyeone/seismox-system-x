"""JetStream adapters; explicit pull/ack, transactional inbox and recoverable outbox.

Raw data stays on durable storage. Messages identify files/ranges and checksums.
Single-machine deployment uses R1; this is replayable messaging, not host HA.
"""

import argparse
import asyncio
import hashlib
import json
import time
from pathlib import Path
import nats
from nats.js.api import (
    StreamConfig,
    ConsumerConfig,
    AckPolicy,
    StorageType,
    DiscardPolicy,
    RetentionPolicy,
)
from nats.errors import TimeoutError as NatsTimeout
from nats.js.errors import NotFoundError
from .config import settings
from . import db, capture_store
from .liveness import beat
from .service_runtime import service_lock

STREAM = "SEISMICX"
SUBJECTS = {
    "waveforms": "seismicx.waveform.ready",
    "association": "seismicx.picks.completed",
    "catalog": "seismicx.event.updated",
}


def status(name, **values):
    # Database-independent status so outages are visible and cannot kill acquisition.
    beat(name, ttl=30, **values)


async def session():
    nc = await nats.connect(
        settings.nats_url,
        token=settings.nats_token or None,
        connect_timeout=2,
        reconnect_time_wait=1,
        max_reconnect_attempts=10,
        pending_size=4 * 1024 * 1024,
    )
    js = nc.jetstream(timeout=3)
    try:
        await js.stream_info(STREAM)
    except NotFoundError:
        await js.add_stream(
            config=StreamConfig(
                name=STREAM,
                subjects=["seismicx.>"],
                storage=StorageType.FILE,
                max_bytes=1024**3,
                max_age=7 * 86400,
                max_msg_size=262144,
                discard=DiscardPolicy.NEW,
                retention=RetentionPolicy.WORK_QUEUE,
                duplicate_window=120,
                num_replicas=1,
            )
        )
    return nc, js


def pending(store):
    return store.rows(
        "SELECT id,subject,payload FROM outbox WHERE published_at IS NULL AND quarantined=0 ORDER BY created_at LIMIT 100"
    )


def mark_published(store, mid):
    with store.connect() as con:
        con.execute("UPDATE outbox SET published_at=? WHERE id=?", (db.now(), mid))


async def publish_round(js):
    count = 0
    # Failure in PostgreSQL must not stop the independent capture outbox relay.
    errors = []
    for store in [capture_store, db] if settings.capture_spool else [db]:
        try:
            for row in await asyncio.to_thread(pending, store):
                await js.publish(
                    row["subject"],
                    row["payload"].encode(),
                    headers={"Nats-Msg-Id": row["id"]},
                )
                await asyncio.to_thread(mark_published, store, row["id"])
                count += 1
        except Exception as exc:
            errors.append(type(exc).__name__)
    return count, errors


def consume_wave(con, payload):
    for name, segment in payload["segments"].items():
        path = Path(name).resolve()
        if not path.is_relative_to((settings.data_dir / "waveforms").resolve()):
            raise ValueError("Waveform reference outside capture storage")
        with path.open("rb") as stream:
            stream.seek(segment["offset"])
            data = stream.read(segment["length"])
        if (
            len(data) != segment["length"]
            or hashlib.sha256(data).hexdigest() != segment["sha256"]
        ):
            raise ValueError("Waveform segment checksum mismatch")
    con.executemany(
        """INSERT INTO waveform_files VALUES (?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE
        SET start=LEAST(waveform_files.start,excluded.start),end=GREATEST(waveform_files.end,excluded.end)""",
        payload["indexes"],
    )
    con.executemany(
        """UPDATE stations SET last_sample=CASE WHEN last_sample IS NULL OR last_sample<?
        THEN ? ELSE last_sample END,last_received=CASE WHEN last_received IS NULL OR last_received<? THEN ? ELSE last_received END,error=NULL WHERE id=?""",
        [(r[3], r[3], r[5], r[5], r[1]) for r in payload["indexes"]],
    )


def consume_association(con, payload):
    from .jobs import enqueue_in_transaction

    for request in payload["jobs"]:
        try:
            enqueue_in_transaction(con, "detect", request["payload"], request["id"])
        except ValueError as exc:
            raise RuntimeError("Scientific queue is full") from exc


def process(lane, body):
    envelope = json.loads(body)
    if (
        envelope.get("schema") != 1
        or envelope.get("subject") != SUBJECTS[lane]
        or not isinstance(envelope.get("id"), str)
    ):
        raise ValueError("Unsupported event envelope")
    mid = envelope["id"]
    with db.connect(timeout=10) as con:
        db.transaction_lock(con, "inbox:" + lane)
        if not con.execute(
            "SELECT 1 FROM inbox WHERE consumer=? AND message_id=?", (lane, mid)
        ).fetchone():
            if lane == "waveforms":
                consume_wave(con, envelope["payload"])
            elif lane == "association":
                consume_association(con, envelope["payload"])
            elif lane == "catalog":
                # Deterministic refresh marker; broadcaster independently reconciles catalog notices.
                con.execute(
                    "INSERT INTO state VALUES ('broadcast:dirty',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (
                        json.dumps(
                            {
                                "event_id": envelope["payload"]["event_id"],
                                "time": db.now(),
                            }
                        ),
                    ),
                )
            con.execute("INSERT INTO inbox VALUES (?,?,?)", (lane, mid, db.now()))
    if lane == "catalog":
        from .broadcast_feed_store import observe_events

        observe_events()  # Unique event IDs make repeated notice reconciliation safe.
    if lane == "waveforms" and settings.capture_spool:
        with capture_store.connect() as con:
            con.execute("DELETE FROM outbox WHERE id=?", (mid,))
    return mid


def dead_letter(lane, message, error, attempts):
    # Persist original bytes and sanitized failure class before terminating delivery.
    mid = hashlib.sha256(message).hexdigest()
    with db.connect() as con:
        con.execute(
            """INSERT INTO message_failures VALUES (?,?,?,?,?,?) ON CONFLICT(consumer,message_id)
            DO UPDATE SET attempts=excluded.attempts,error=excluded.error""",
            (
                lane,
                mid,
                message.decode("utf8", errors="replace"),
                type(error).__name__,
                attempts,
                db.now(),
            ),
        )
    try:
        original_id = json.loads(message)["id"]
    except (ValueError, KeyError, TypeError):
        return
    owner = capture_store if lane == "waveforms" and settings.capture_spool else db
    with owner.connect() as con:
        con.execute("UPDATE outbox SET quarantined=1 WHERE id=?", (original_id,))


async def consume_loop(lane):
    name = "bus_" + lane
    while True:
        nc = None
        try:
            nc, js = await session()
            durable = lane + "-v1"
            sub = await js.pull_subscribe(
                SUBJECTS[lane],
                durable=durable,
                stream=STREAM,
                config=ConsumerConfig(
                    durable_name=durable,
                    ack_policy=AckPolicy.EXPLICIT,
                    ack_wait=60,
                    max_deliver=-1,
                    max_ack_pending=16,
                    filter_subject=SUBJECTS[lane],
                ),
            )
            while True:
                status(name.replace("_", "-"), connected=nc.is_connected)
                try:
                    messages = await sub.fetch(1, timeout=1)
                except NatsTimeout:
                    continue
                for message in messages:
                    try:
                        await asyncio.to_thread(process, lane, message.data)
                        await message.ack_sync(timeout=3)
                    except Exception as exc:
                        attempts = message.metadata.num_delivered
                        # Infrastructure failures always retry. Domain poison goes to a durable DLQ.
                        if (
                            isinstance(exc, (ValueError, KeyError, TypeError))
                            and attempts >= 8
                        ):
                            await asyncio.to_thread(
                                dead_letter, lane, message.data, exc, attempts
                            )
                            await message.term()
                        else:
                            await message.nak(delay=min(30, 2 ** min(attempts, 5)))
                        status(
                            name.replace("_", "-"),
                            connected=True,
                            error=type(exc).__name__,
                        )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status(name.replace("_", "-"), connected=False, error=type(exc).__name__)
            await asyncio.sleep(2)
        finally:
            if nc:
                await nc.close()


def housekeeping():
    # A lost broker disk can replay capture references from its original durable outbox.
    # Reset older published-but-unconsumed messages; the inbox protects all duplicate effects.
    cutoff = time.time() - 300
    with capture_store.connect() as con:
        if settings.capture_spool:
            con.execute(
                "UPDATE outbox SET published_at=NULL WHERE quarantined=0 AND published_at IS NOT NULL AND sx_epoch(published_at)<?",
                (cutoff,),
            )
    with db.connect() as con:
        con.execute(
            "DELETE FROM outbox WHERE quarantined=0 AND published_at IS NOT NULL AND sx_epoch(published_at)<? AND EXISTS (SELECT 1 FROM inbox WHERE message_id=outbox.id)",
            (time.time() - 7 * 86400,),
        )
        # Central messages remain until their durable inbox has been committed.
        for lane, subject in SUBJECTS.items():
            if lane == "waveforms":
                continue
            con.execute(
                """UPDATE outbox SET published_at=NULL WHERE subject=? AND quarantined=0 AND published_at IS NOT NULL
                AND sx_epoch(published_at)<? AND NOT EXISTS (SELECT 1 FROM inbox WHERE consumer=? AND message_id=outbox.id)""",
                (subject, cutoff, lane),
            )
        con.execute(
            "DELETE FROM inbox WHERE sx_epoch(processed_at)<?",
            (time.time() - 14 * 86400,),
        )


async def publish_loop():
    while True:
        nc = None
        try:
            nc, js = await session()
            synced = 0
            while True:
                sent, errors = await publish_round(js)
                if time.monotonic() - synced > 10:
                    try:
                        if settings.capture_spool:
                            await asyncio.to_thread(capture_store.sync_stations)
                        await asyncio.to_thread(housekeeping)
                    except Exception as exc:
                        errors.append(type(exc).__name__)
                    synced = time.monotonic()
                status(
                    "bus-publish",
                    connected=nc.is_connected,
                    sent=sent,
                    error=",".join(errors) or None,
                )
                await asyncio.sleep(0.1 if sent else 1)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status("bus-publish", connected=False, error=type(exc).__name__)
            await asyncio.sleep(2)
        finally:
            if nc:
                await nc.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--role", choices=["publish", *SUBJECTS], required=True)
    args = parser.parse_args()
    name = "bus-" + args.role
    if not settings.nats_url:
        raise SystemExit("NATS URL required for bus services")
    capture_store.init_db()
    with service_lock(name):
        asyncio.run(
            publish_loop() if args.role == "publish" else consume_loop(args.role)
        )


if __name__ == "__main__":
    main()
