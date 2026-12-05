"""Disk accounting and retention do not run on the ingestion supervisor loop."""

import time
from .waveform_storage import storage_guard
from .storage_state import problem as problem
from .capture_store import init_db, telemetry
from .db import now
from .liveness import beat
from .service_runtime import service_lock


def main():
    init_db()
    with service_lock("storage"):
        while True:
            beat("storage", ttl=180, phase="checking")
            try:
                storage_guard()
                telemetry("collector-storage", {"error": None, "checked_at": now()})
            except Exception as exc:
                telemetry(
                    "collector-storage", {"error": str(exc)[:500], "checked_at": now()}
                )
            beat("storage", ttl=90, phase="idle")
            time.sleep(60)


if __name__ == "__main__":
    main()
