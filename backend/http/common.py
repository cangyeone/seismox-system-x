"""Shared event lookup contract for HTTP commands and queries."""

from fastapi import HTTPException
from ..db import one


def require_event(eid):
    event = one("SELECT * FROM events WHERE id=?", (eid,))
    if not event:
        raise HTTPException(404, "事件不存在")
    return event
