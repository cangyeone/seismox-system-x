"""Portable, indexed catalog filtering; stale science results never qualify an event."""

from typing import Literal

QualityFilter = Literal["all", "pass", "needs_review", "insufficient"]
TypeFilter = Literal[
    "all", "unknown", "earthquake", "blast", "noise", "landslide", "other"
]


def clause(quality, event_type):
    sql = ""
    values = []
    if quality != "all":
        sql += " AND EXISTS (SELECT 1 FROM event_science_index s WHERE s.event_id=events.id AND s.event_version=events.version AND s.quality=?)"
        values.append(quality)
    if event_type == "unknown":
        sql += " AND NOT EXISTS (SELECT 1 FROM event_science_index s WHERE s.event_id=events.id AND s.event_version=events.version AND s.label!='unknown') AND NOT EXISTS (SELECT 1 FROM event_labels l WHERE l.event_id=events.id AND l.event_version=events.version AND l.label!='unknown')"
    elif event_type != "all":
        sql += " AND (EXISTS (SELECT 1 FROM event_science_index s WHERE s.event_id=events.id AND s.event_version=events.version AND s.label=?) OR EXISTS (SELECT 1 FROM event_labels l WHERE l.event_id=events.id AND l.event_version=events.version AND l.label=?))"
        values.extend([event_type, event_type])
    return sql, values
