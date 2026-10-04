"""Requeue an inspected dead letter. Never blindly retry all failed scientific jobs."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.db import connect, audit
from backend.events import emit
from backend.config import settings
from backend import capture_store


def replay(consumer, message_id, reason):
    with connect() as con:
        row = con.execute(
            "SELECT * FROM message_failures WHERE consumer=? AND message_id=?",
            (consumer, message_id),
        ).fetchone()
        if not row:
            raise ValueError("Dead letter not found")
        envelope = json.loads(row["payload"])
        new_id = envelope["id"]
        if consumer == "waveforms" and settings.capture_spool:
            with capture_store.connect() as local:
                local.execute(
                    "UPDATE outbox SET quarantined=0,published_at=NULL WHERE id=?",
                    (new_id,),
                )
        else:
            emit(con, envelope["subject"], envelope["payload"], event_id=new_id)
            con.execute(
                "UPDATE outbox SET quarantined=0,published_at=NULL WHERE id=?",
                (new_id,),
            )
        audit(
            con,
            "message",
            message_id,
            {"consumer": consumer, "error": row["error"]},
            {"requeued_id": new_id},
            reason,
        )
        con.execute(
            "DELETE FROM message_failures WHERE consumer=? AND message_id=?",
            (consumer, message_id),
        )
        return new_id


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument(
        "--consumer", required=True, choices=["waveforms", "association", "catalog"]
    )
    p.add_argument("--message-id", required=True)
    p.add_argument("--reason", required=True)
    a = p.parse_args()
    if len(a.reason) < 4:
        raise SystemExit("Explain the repair before replaying")
    print(json.dumps({"requeued_id": replay(a.consumer, a.message_id, a.reason)}))
