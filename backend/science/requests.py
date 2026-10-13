"""Transactional requests isolate catalog writes from science queue pressure."""

import hashlib
import json
from ..db import now, connect, transaction_lock


def request_updates(con, event_id, configuration=None, refine=False):
    event = con.execute(
        "SELECT version,status,source FROM events WHERE id=?", (event_id,)
    ).fetchone()
    if not event:
        return
    if configuration is None:
        from ..runtime_settings import snapshot

        configuration = snapshot()
    payload = {
        "event_id": event_id,
        "version": event["version"],
        "_configuration": configuration,
    }
    kinds = ["quality"]
    science = configuration["config"].get("science", {})
    if (
        refine
        and event["status"] == "candidate"
        and event["source"] == "SeismicX"
        and science.get("refinement_enabled")
    ):
        kinds.append("refine")
    for kind in kinds:
        con.execute(
            "DELETE FROM science_requests WHERE event_id=? AND kind=? AND event_version<?",
            (event_id, kind, event["version"]),
        )
        key = hashlib.sha256(
            f"{kind}|{event_id}|{event['version']}|{configuration['revision']}".encode()
        ).hexdigest()
        con.execute(
            "INSERT INTO science_requests VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            (key, event_id, kind, event["version"], json.dumps(payload), now()),
        )


def dispatch(kinds):
    from ..jobs import enqueue_in_transaction

    count = 0
    kinds = set(kinds or ()) & {"quality", "refine"}
    if not kinds:
        return 0
    with connect() as con:
        transaction_lock(con, "science-dispatch")
        requests = con.execute(
            "SELECT * FROM science_requests WHERE kind IN ("
            + ",".join("?" for _ in kinds)
            + ") ORDER BY created_at LIMIT 20",
            tuple(sorted(kinds)),
        ).fetchall()
        for item in requests:
            event = con.execute(
                "SELECT version FROM events WHERE id=?", (item["event_id"],)
            ).fetchone()
            if event and event["version"] == item["event_version"]:
                try:
                    enqueue_in_transaction(
                        con, item["kind"], json.loads(item["payload"]), item["id"]
                    )
                    count += 1
                except (
                    ValueError
                ):  # Bounded queue full; durable request remains pending.
                    break
            con.execute("DELETE FROM science_requests WHERE id=?", (item["id"],))
    return count


def detail(event_id, public=False):
    from ..db import one

    event = one("SELECT version FROM events WHERE id=?", (event_id,))
    result = {}
    for name, table in (
        ("quality", "event_assessments"),
        ("refinement", "phase_refinements"),
    ):
        row = one(f"SELECT * FROM {table} WHERE event_id=?", (event_id,))
        if row:
            value = json.loads(row["report"])
            value.update(
                event_version=row["event_version"],
                stale=not event or row["event_version"] != event["version"],
            )
            if public and name == "refinement":
                value = {
                    k: v
                    for k, v in value.items()
                    if k
                    in {
                        "status",
                        "method",
                        "count",
                        "event_version",
                        "stale",
                        "applied",
                    }
                }
            result[name] = value
    label = one(
        "SELECT label,event_version FROM event_labels WHERE event_id=?", (event_id,)
    )
    if label:
        result["label"] = {
            **label,
            "stale": not event or label["event_version"] != event["version"],
        }
    return result
