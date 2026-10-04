"""Waveform reads and waveform presentation tasks."""

from ..db import STORAGE_ERRORS
from fastapi import APIRouter, HTTPException, Query, Request
from ..db import one
from ..schemas import WindowInput
from .common import require_event

router = APIRouter()


@router.get("/api/broadcast/events/{eid}/waves")
@router.post("/api/broadcast/events/{eid}/waves")
async def broadcast_waves(eid: str, request: Request):
    event = require_event(eid)
    return request.app.state.waveforms.waves(event, request.method == "POST")


@router.get("/api/waveforms/{sid}")
def waveform(
    sid: str, start: str, end: str, points: int = Query(1200, ge=400, le=6000)
):
    from ..sources import waveforms_view

    station = one("SELECT * FROM stations WHERE id=?", (sid,))
    if not station:
        raise HTTPException(404, "台站不存在")
    window = WindowInput(start=start, end=end, station_ids=[sid])
    try:
        return waveforms_view(station, window.start, window.end, points)
    except STORAGE_ERRORS:
        raise
    except Exception as exc:
        raise HTTPException(502, "该时段真实波形暂不可用，请稍后重试") from exc
