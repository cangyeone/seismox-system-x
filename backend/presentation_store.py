"""Shared materialized results for read-only presentation clients."""

import json
from .db import one, connect, now


def cached(key):
    item = one("SELECT payload FROM broadcast_cache WHERE cache_key=?", (key,))
    return json.loads(item["payload"]) if item else None


def save(key, payload):
    with connect() as db:
        db.execute(
            "INSERT OR REPLACE INTO broadcast_cache VALUES (?,?,?)",
            (key, json.dumps(payload, ensure_ascii=False), now()),
        )
    return payload
