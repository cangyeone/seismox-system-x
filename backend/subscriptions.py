"""Stable station partitioning used by both SeedLink protocol adapters."""

import zlib
from .capture_store import rows


def subscriptions(args):
    shard, shards = getattr(args, "shard", 0), getattr(args, "shards", 1)
    return [
        s
        for s in rows("SELECT * FROM stations WHERE enabled=1 ORDER BY id")
        if zlib.crc32((s["network"] + "_" + s["station"]).encode()) % shards == shard
    ]
