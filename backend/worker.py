"""Stateless scientific worker: disposable scratch, portable artifacts, fenced DB writes."""

import json
import logging
import threading
import time
from .db import STORAGE_ERRORS, connect, now, init_db
from .config import settings
from .jobs import enqueue as enqueue
from .job_leases import claim_next, identity, renew, fence, bind, workdir, LeaseLost
from .liveness import beat


def process_one(owner=None, service_name="worker", kinds=None):
    found = claim_next(owner or identity(), kinds)
    if found is None:
        return False
    job, claim = found
    stop = threading.Event()
    progress_ttl = (
        180
        if job["kind"] in {"quality", "refine"}
        else 300
        if job["kind"] in {"dataset", "train"}
        else 3600
    )

    def heartbeat():
        while not stop.wait(settings.worker_lease_seconds / 3):
            try:
                renew(claim)
            except Exception:
                logging.exception("Scientific lease renewal failed for %s", job["id"])
                return

    lease_thread = threading.Thread(target=heartbeat, daemon=True)
    lease_thread.start()
    beat(
        service_name,
        ttl=progress_ttl,
        phase="processing",
        job=job["id"],
        owner=claim.owner,
    )

    def progress(message):
        beat(
            service_name,
            ttl=progress_ttl,
            phase="processing",
            job=job["id"],
            owner=claim.owner,
        )
        with connect() as con:
            fence(con, claim)
            con.execute(
                "UPDATE jobs SET progress=?,updated_at=? WHERE id=?",
                (message, now(), job["id"]),
            )

    try:
        with bind(claim):
            if job["kind"] == "sync":
                from .sources import sync_all

                result = sync_all()
            elif job["kind"] in {"quality", "refine", "dataset", "train"}:
                from .science import quality, refinement, datasets, training

                result = {
                    "quality": quality.run,
                    "refine": refinement.run,
                    "dataset": datasets.export,
                    "train": training.run,
                }[job["kind"]](job["id"], json.loads(job["payload"]), progress)
            else:
                from .algorithms import detect, relocate, magnitude

                result = {
                    "detect": detect,
                    "relocate": relocate,
                    "magnitude": magnitude,
                }[job["kind"]](job["id"], json.loads(job["payload"]), progress)
                if job["kind"] in {"relocate", "magnitude"}:
                    from .science.requests import request_updates

                    payload = json.loads(job["payload"])
                    with connect() as con:
                        fence(con, claim)
                        request_updates(
                            con, payload["event_id"], payload.get("_configuration")
                        )
            from .storage_refs import archive_run

            manifest = archive_run(workdir(job["id"]))
            with connect() as con:
                fence(con, claim)
                con.execute(
                    "INSERT INTO job_artifacts VALUES (?,?,?,?)",
                    (job["id"], claim.token, manifest, now()),
                )
                con.execute(
                    "UPDATE jobs SET status='completed',result=?,progress='完成',updated_at=? WHERE id=?",
                    (
                        json.dumps(
                            {**result, "artifacts": manifest}, ensure_ascii=False
                        ),
                        now(),
                        job["id"],
                    ),
                )
    except LeaseLost:
        logging.warning("Discarded stale worker completion for %s", job["id"])
    except Exception as exc:
        logging.exception("Job %s failed", job["id"])
        with connect() as con:
            try:
                fence(con, claim)
            except LeaseLost:
                return True
            con.execute(
                "UPDATE jobs SET status='failed',error=?,updated_at=? WHERE id=?",
                (str(exc)[-3000:], now(), job["id"]),
            )
    finally:
        stop.set()
        lease_thread.join(timeout=5)
    return True


def main():
    import argparse
    from .service_runtime import service_lock

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--id", default="", help="Distinct local process slot, e.g. worker-2"
    )
    parser.add_argument(
        "--kinds",
        nargs="+",
        choices=[
            "detect",
            "relocate",
            "magnitude",
            "sync",
            "quality",
            "refine",
            "dataset",
            "train",
        ],
    )
    args = parser.parse_args()
    init_db()
    owner = args.id or identity()
    # Locks prevent duplicate local slots only. Remote workers own separate DB leases.
    if args.id and not __import__("re").fullmatch(r"[A-Za-z0-9_-]{1,64}", args.id):
        raise SystemExit("Invalid local worker slot")
    with service_lock(args.id or "worker"):
        while True:
            try:
                beat(args.id or "worker", ttl=30, phase="idle", owner=owner)
                if args.kinds and "magnitude" in args.kinds:
                    from .magnitudes import dispatch

                    dispatch()
                from .science.requests import dispatch as science_dispatch

                science_dispatch(args.kinds or ("quality", "refine"))
                if not process_one(owner, args.id or "worker", args.kinds):
                    time.sleep(1)
            except STORAGE_ERRORS:
                logging.exception(
                    "Worker storage unavailable; leases recover only expired work"
                )
                raise


if __name__ == "__main__":
    main()
