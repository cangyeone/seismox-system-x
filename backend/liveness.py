"""Atomic, database-independent progress leases for local process supervision."""

import json
import os
import re
import time
from .config import settings


def beat(name, ttl=30, **details):
    if not re.fullmatch(r"[a-z0-9-]+", name):
        raise ValueError("Invalid service name")
    folder = settings.data_dir / "heartbeats"
    folder.mkdir(parents=True, exist_ok=True)
    value = {
        "pid": os.getpid(),
        "time": time.time(),
        "monotonic": time.monotonic(),
        "ttl": ttl,
        **details,
    }
    target = folder / (name + ".json")
    temporary = folder / (name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value))
    temporary.replace(target)
    return value


def read(name, data_dir=None):
    try:
        return json.loads(
            (
                (data_dir or settings.data_dir) / "heartbeats" / (name + ".json")
            ).read_text()
        )
    except (OSError, ValueError):
        return None


def expired(value, pid, clock=None):
    if not value or value.get("pid") != pid:
        return True
    try:
        age = (time.monotonic() if clock is None else clock) - value["monotonic"]
        return age < 0 or age > value["ttl"]
    except (KeyError, TypeError):
        return True
