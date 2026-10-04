"""Versioned domain envelopes. Write an outbox entry inside the owner's transaction."""

import json
import uuid
from .db import now


def emit(db, subject, payload, event_id=None):
    event_id = event_id or uuid.uuid4().hex
    envelope = {
        "id": event_id,
        "schema": 1,
        "subject": subject,
        "time": now(),
        "payload": payload,
    }
    body = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    if len(body.encode()) > 262144:
        raise ValueError("Domain message exceeds 256 KiB")
    db.execute(
        "INSERT INTO outbox(id,subject,payload,created_at) VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
        (event_id, subject, body, now()),
    )
    return event_id
