"""Persistent job worker. CPU algorithms run outside the API process."""

import json
import logging
from .db import STORAGE_ERRORS
import time
from .db import transaction_lock, connect, now, init_db
from .config import settings
from .jobs import (
    enqueue as enqueue,
)  # Compatibility for integrations using the old import.
from .liveness import beat


def process_one():
    with connect() as db:
        transaction_lock(db, "worker")
        row = db.execute(
            "SELECT * FROM jobs WHERE status='queued' ORDER BY created_at LIMIT 1"
        ).fetchone()
        if row is None:
            return False
        job = dict(row)
        db.execute(
            "UPDATE jobs SET status='running',updated_at=? WHERE id=?",
            (now(), job["id"]),
        )
    beat("worker", ttl=3600, phase="processing", job=job["id"])

    def progress(message):
        with connect() as db:
            db.execute(
                "UPDATE jobs SET progress=?,updated_at=? WHERE id=?",
                (message, now(), job["id"]),
            )

    try:
        if job["kind"] == "sync":
            from .sources import sync_all

            result = sync_all()
        else:
            from .algorithms import detect, relocate, magnitude

            result = {"detect": detect, "relocate": relocate, "magnitude": magnitude}[
                job["kind"]
            ](job["id"], json.loads(job["payload"]), progress)
        with connect() as db:
            db.execute(
                "UPDATE jobs SET status='completed',result=?,progress='完成',updated_at=? WHERE id=?",
                (json.dumps(result, ensure_ascii=False), now(), job["id"]),
            )
    except Exception as exc:
        logging.exception("Job %s failed", job["id"])
        with connect() as db:
            db.execute(
                "UPDATE jobs SET status='failed',error=?,updated_at=? WHERE id=?",
                (str(exc)[-3000:], now(), job["id"]),
            )
    return True


def main():
    import fcntl

    init_db()
    # A single SQLite worker per data directory; API restarts never requeue active jobs.
    lock = (settings.data_dir / "worker.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with connect() as db:
        db.execute(
            "UPDATE jobs SET status='failed',error='工作进程中断，请重试',updated_at=? WHERE status='running'",
            (now(),),
        )
    import threading

    def heartbeat():
        from .db import state

        while True:
            try:
                state("worker", {"heartbeat": now()})
            except STORAGE_ERRORS:
                logging.exception("Worker heartbeat storage unavailable")
            time.sleep(5)

    threading.Thread(target=heartbeat, daemon=True).start()
    while True:
        try:
            beat("worker", ttl=30, phase="idle")
            if not process_one():
                time.sleep(1)
        except STORAGE_ERRORS:
            # A claimed job must not remain stuck as 'running' while this worker
            # silently consumes more jobs. The supervisor restarts us; startup
            # recovery marks interrupted scientific jobs failed for review.
            logging.exception("Worker storage unavailable; supervised restart required")
            raise


if __name__ == "__main__":
    main()
