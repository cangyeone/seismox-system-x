"""JetStream adapters; explicit pull/ack, transactional inbox and recoverable outbox.

Raw data stays on durable storage. Messages identify files/ranges and checksums.
Single-machine deployment uses R1; this is replayable messaging, not host HA.
"""

import argparse
import asyncio
import hashlib
import json
import time
from .config import settings
from . import db, capture_store
from .liveness import beat
from .service_runtime import service_lock

from .adapters.jetstream import STREAM as STREAM, session as session
from .message_bus import open_bus, enabled

SUBJECTS = {
    "waveforms": "seismicx.waveform.ready",
    "association": "seismicx.picks.completed",
    "catalog": "seismicx.event.updated",
}


def status(name, ttl=30, **values):
    # Database-independent status so outages are visible and cannot kill acquisition.
    beat(name, ttl=ttl, **values)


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
                status("bus-publish", ttl=180, connected=True, phase="publishing")
                body = row["payload"]
                if row["subject"] == SUBJECTS["waveforms"]:
                    from .storage_refs import relay_waveform

                    envelope = json.loads(body)
                    envelope["payload"] = await asyncio.to_thread(
                        relay_waveform, envelope["payload"]
                    )
                    body = json.dumps(envelope, separators=(",", ":"))
                await js.publish(
                    row["subject"],
                    body.encode(),
                    message_id=row["id"],
                )
                await asyncio.to_thread(mark_published, store, row["id"])
                count += 1
        except Exception as exc:
            errors.append(type(exc).__name__)
    return count, errors


def validate_wave(payload):
    from .storage_refs import read_bytes, local_path

    for name, segment in payload["segments"].items():
        if not name.startswith(("sxcap://", "sxobj:///")) and not local_path(
            name
        ).is_relative_to((settings.data_dir / "waveforms").resolve()):
            raise ValueError("Waveform reference outside capture storage")
        data = read_bytes(name, segment["offset"], segment["length"])
        if (
            len(data) != segment["length"]
            or hashlib.sha256(data).hexdigest() != segment["sha256"]
        ):
            raise ValueError("Waveform segment checksum mismatch")
    if any(row[0] not in payload["segments"] for row in payload["indexes"]):
        raise ValueError("Waveform index has no verified segment")


def consume_wave(con, payload):
    con.executemany(
        """INSERT INTO waveform_files VALUES (?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE
        SET start=LEAST(waveform_files.start,excluded.start),end=GREATEST(waveform_files.end,excluded.end)""",
        payload["indexes"],
    )
    if payload.get("repair"):
        return  # Historical samples must never make a disconnected live station look fresh.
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
    if lane == "waveforms" and not db.one(
        "SELECT 1 FROM inbox WHERE consumer=? AND message_id=?", (lane, mid)
    ):
        validate_wave(
            envelope["payload"]
        )  # Object I/O must not hold a SQL transaction open.
    with db.connect(timeout=10) as con:
        db.transaction_lock(con, "inbox:" + lane + ":" + mid)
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
    if (
        lane == "waveforms"
        and settings.capture_spool
        and envelope["payload"].get("capture_node", settings.node_id)
        == settings.node_id
    ):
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
    name = "bus-" + lane
    while True:
        transport = None
        try:
            transport = await open_bus()
            while True:
                status(name, connected=transport.connected)
                message = await transport.receive(SUBJECTS[lane], lane + "-v1")
                if message is None:
                    continue
                try:
                    status(name, ttl=180, connected=True, phase="applying")
                    applying = asyncio.create_task(
                        asyncio.to_thread(process, lane, message.data)
                    )
                    # Broker visibility leases and process progress are different:
                    # extending delivery never refreshes the watchdog's work deadline.
                    try:
                        while not applying.done():
                            finished, _ = await asyncio.wait([applying], timeout=15)
                            if not finished:
                                await message.extend()
                    finally:
                        # Retrieve the domain result even if transport renewal fails;
                        # do not accumulate abandoned database-writing threads.
                        await asyncio.shield(applying)
                    await message.ack()
                except Exception as exc:
                    attempts = message.attempts
                    if (
                        isinstance(exc, (ValueError, KeyError, TypeError))
                        and attempts >= 8
                    ):
                        await asyncio.to_thread(
                            dead_letter, lane, message.data, exc, attempts
                        )
                        await message.discard()
                    else:
                        await message.retry(min(30, 2 ** min(attempts, 5)))
                    status(name, connected=True, error=type(exc).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status(name, connected=False, error=type(exc).__name__)
            await asyncio.sleep(2)
        finally:
            if transport:
                await transport.close()


def housekeeping():
    # A lost broker disk can replay capture references from its original durable outbox.
    # Reset older published-but-unconsumed messages; the inbox protects all duplicate effects.
    cutoff = time.time() - 300
    with capture_store.connect() as con:
        if settings.capture_spool:
            candidates = con.execute(
                "SELECT id FROM outbox WHERE published_at IS NOT NULL ORDER BY published_at LIMIT 1000"
            ).fetchall()
            if candidates:
                marks = ",".join("?" for _ in candidates)
                acknowledged = db.rows(
                    f"SELECT message_id FROM inbox WHERE consumer='waveforms' AND message_id IN ({marks})",
                    [r[0] for r in candidates],
                )
                con.executemany(
                    "DELETE FROM outbox WHERE id=?",
                    [(r["message_id"],) for r in acknowledged],
                )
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
        transport = None
        try:
            transport = await open_bus()
            synced = 0
            while True:
                sent, errors = await publish_round(transport)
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
                    connected=transport.connected,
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
            if transport:
                await transport.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--role", choices=["publish", *SUBJECTS], required=True)
    args = parser.parse_args()
    name = "bus-" + args.role
    if not enabled():
        raise SystemExit("Configure a durable message transport for bus services")
    capture_store.init_db()
    with service_lock(name):
        asyncio.run(
            publish_loop() if args.role == "publish" else consume_loop(args.role)
        )


if __name__ == "__main__":
    main()
