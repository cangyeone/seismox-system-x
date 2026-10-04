"""Atomic, database-independent progress leases for local process supervision."""

import json
import math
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
        value = json.loads(
            (
                (data_dir or settings.data_dir) / "heartbeats" / (name + ".json")
            ).read_text()
        )
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def expired(value, pid, clock=None):
    if not isinstance(value, dict) or not pid or value.get("pid") != pid:
        return True
    try:
        age = (time.monotonic() if clock is None else clock) - value["monotonic"]
        ttl = value["ttl"]
        return not (math.isfinite(age) and math.isfinite(ttl) and 0 <= age <= ttl)
    except (KeyError, TypeError):
        return True
