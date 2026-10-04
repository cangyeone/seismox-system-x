"""Shared materialized results for read-only presentation clients."""

import json
from .db import one, connect, now


def cached(key):
    item = one("SELECT payload FROM broadcast_cache WHERE cache_key=?", (key,))
    return json.loads(item["payload"]) if item else None


def save(key, payload):
    with connect() as db:
        db.execute(
            "INSERT INTO broadcast_cache VALUES (?,?,?) ON CONFLICT(cache_key) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at",
            (key, json.dumps(payload, ensure_ascii=False), now()),
        )
    return payload
