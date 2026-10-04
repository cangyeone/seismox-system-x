"""Bulletin queries and notice persistence independent of upstream synchronizers."""

from datetime import datetime, timedelta, timezone
from .db import connect, rows, one, state, now
from .geography import distance
from .config import settings


def epoch(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def same_event(a, b):
    """Conservative presentation grouping only; scientific catalogs stay separate."""
    return (
        a["source"] != b["source"]
        and abs(epoch(a["origin_time"]) - epoch(b["origin_time"])) <= 60
        and distance(a, b) <= 80
        and (
            a["magnitude"] is None
            or b["magnitude"] is None
            or abs(a["magnitude"] - b["magnitude"]) <= 0.8
        )
    )


def observe_events(baseline=False):
    """Cold-start/imported history/revisions never become new-earthquake alerts."""
    cutoff = datetime.now(timezone.utc).timestamp() - 86400 * 8
    candidates = rows(
        "SELECT * FROM events WHERE status!='rejected' ORDER BY origin_time DESC LIMIT 3000"
    )
    known_sources = {
        e["source"]: bool(state("broadcast:source:" + e["source"])) for e in candidates
    }
    recent_notices = rows(
        "SELECT e.* FROM broadcast_notices n JOIN events e ON e.id=n.event_id ORDER BY n.seq DESC LIMIT 200"
    )
    with connect() as db:
        for event in candidates:
            inserted = db.execute(
                "INSERT INTO broadcast_seen VALUES (?,?) ON CONFLICT DO NOTHING",
                (event["id"], now()),
            ).rowcount
            if (
                not inserted
                or baseline
                or not known_sources[event["source"]]
                or event["source"] == "manual"
            ):
                continue
            age = datetime.now(timezone.utc).timestamp() - epoch(event["origin_time"])
            # Late arrivals remain in the replay catalog; only recent origins interrupt.
            if not -60 <= age <= 7200 or any(
                same_event(event, other) for other in recent_notices
            ):
                continue
            db.execute(
                "INSERT INTO broadcast_notices(event_id,received_at) VALUES (?,?) ON CONFLICT DO NOTHING",
                (event["id"], now()),
            )
            recent_notices.append(event)
        # Notices are a bounded delivery log, not the authoritative earthquake archive.
        db.execute(
            "DELETE FROM broadcast_notices WHERE seq < (SELECT COALESCE(MAX(seq),0)-1000 FROM broadcast_notices)"
        )
        db.execute(
            "DELETE FROM broadcast_cache WHERE updated_at < ?",
            (
                datetime.fromtimestamp(cutoff, timezone.utc)
                .isoformat()
                .replace("+00:00", "Z"),
            ),
        )
    for source in known_sources:
        state("broadcast:source:" + source, {"initialized": True})


def presentation_events():
    cutoff = (
        (datetime.now(timezone.utc) - timedelta(days=7))
        .isoformat()
        .replace("+00:00", "Z")
    )
    events = rows(
        "SELECT * FROM events WHERE origin_time>=? AND status!='rejected' ORDER BY origin_time DESC LIMIT 300",
        (cutoff,),
    )
    result = []
    for event in events:
        duplicate = next((e for e in result if same_event(event, e)), None)
        if duplicate:
            duplicate.setdefault("also_reported_by", []).append(event["source"])
            duplicate.setdefault("alternate_reports", []).append(event)
        else:
            result.append(event)
    return result[:100]


def feed(after=None):
    seq = one("SELECT COALESCE(MAX(seq),0) AS seq FROM broadcast_notices")["seq"]
    notices = (
        []
        if after is None
        else rows(
            "SELECT n.seq,n.received_at,e.* FROM broadcast_notices n JOIN events e ON e.id=n.event_id WHERE n.seq>? AND e.status!='rejected' ORDER BY n.seq LIMIT 100",
            (after,),
        )
    )
    # Advance to the last delivered entry, so reconnect bursts cannot skip notices.
    cursor = notices[-1]["seq"] if notices else seq
    return {
        "events": presentation_events(),
        "notices": notices,
        "cursor": cursor,
        "time": now(),
        "poll_seconds": max(30, settings.catalog_poll_seconds),
        "sources": {"USGS": state("source:catalog"), "CENC": state("source:cenc")},
        "delivery": "公开源发布后轮询接收；不等同于地震预警",
    }
