"""Submission contract shared by API, collectors and scientific workers."""

import json
import uuid
from .db import transaction_lock, connect, now
from .config import settings


def enqueue(kind, payload):
    if kind in ("detect", "relocate"):
        from .runtime_settings import task_config

        payload = task_config(payload)
    if kind == "magnitude":
        from .magnitudes import request

        payload = request(payload)
    job_id = uuid.uuid4().hex
    with connect() as db:
        enqueue_in_transaction(db, kind, payload, job_id)
    return {"id": job_id, "status": "queued"}


def enqueue_in_transaction(db, kind, payload, job_id):
    transaction_lock(db, "jobs")
    if db.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
        return
    if (
        db.execute(
            "SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')"
        ).fetchone()[0]
        >= settings.queue_capacity
    ):
        raise ValueError("任务队列已满，请稍后提交")
    db.execute(
        "INSERT INTO jobs(id,kind,payload,created_at,updated_at) VALUES (?,?,?,?,?)",
        (job_id, kind, json.dumps(payload), now(), now()),
    )
