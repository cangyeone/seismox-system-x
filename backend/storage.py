"""Disk accounting and retention do not run on the ingestion supervisor loop."""

import time
from .collector import storage_guard
from .db import init_db, state, now
from .liveness import beat, read, expired
from .service_runtime import service_lock


def problem():
    """Fail closed when disk checks stop; let their owner recover independently."""
    lease = read("storage")
    if not lease or expired(lease, lease.get("pid")):
        return "存储检查等待恢复，采集暂缓"
    return (state("collector-storage") or {}).get("error")


def main():
    init_db()
    with service_lock("storage"):
        while True:
            beat("storage", ttl=180, phase="checking")
            try:
                storage_guard()
                state("collector-storage", {"error": None, "checked_at": now()})
            except Exception as exc:
                state(
                    "collector-storage", {"error": str(exc)[:500], "checked_at": now()}
                )
            beat("storage", ttl=90, phase="idle")
            time.sleep(60)


if __name__ == "__main__":
    main()
