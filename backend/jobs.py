"""Submission contract shared by API, collectors and scientific workers."""

import json
import uuid
from .db import connect, now
from .config import settings


def enqueue(kind, payload):
    if kind in ("detect", "relocate"):
        from .runtime_settings import task_config

        payload = task_config(payload)
    job_id = uuid.uuid4().hex
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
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
    return {"id": job_id, "status": "queued"}
