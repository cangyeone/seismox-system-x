"""Administrator commands, optimistic edits, audit and scientific job submission."""

import uuid
from fastapi import APIRouter, HTTPException, Query, Request
from ..config import settings
from ..db import connect, rows, one, now, audit
from ..schemas import (
    EventInput,
    EventEdit,
    StationInput,
    PickInput,
    WindowInput,
    LocationInput,
    MagnitudeInput,
)
from ..runtime_settings import UpdateConfig
from ..jobs import enqueue
from .common import require_event

router = APIRouter()


@router.post("/api/stations")
def add_station(data: StationInput):
    value = data.model_dump()
    sid = f"{data.network}.{data.station}.{data.location}"
    with connect() as db:
        if db.execute("SELECT 1 FROM stations WHERE id=?", (sid,)).fetchone():
            raise HTTPException(409, "台站已存在")
        value.update(id=sid, updated_at=now())
        db.execute(
            f"INSERT INTO stations({','.join(value)}) VALUES ({','.join('?' for _ in value)})",
            list(value.values()),
        )
        audit(db, "station", sid, None, value, "添加台站")
    return value


@router.patch("/api/stations/{sid}")
def edit_station(sid: str, data: StationInput):
    with connect() as db:
        old = db.execute("SELECT * FROM stations WHERE id=?", (sid,)).fetchone()
        if not old:
            raise HTTPException(404, "台站不存在")
        if sid != f"{data.network}.{data.station}.{data.location}":
            raise HTTPException(422, "台站标识不可修改，请另建台站")
        value = data.model_dump()
        db.execute(
            f"UPDATE stations SET {','.join(k + '=?' for k in value)},updated_at=? WHERE id=?",
            [*value.values(), now(), sid],
        )
        audit(db, "station", sid, dict(old), value, "更新台站配置")
    return {"id": sid, **value}


@router.post("/api/events")
def create_event(data: EventInput):
    value = data.model_dump()
    value.update(
        id="manual:" + uuid.uuid4().hex[:16],
        source="manual",
        status="manual",
        updated_at=now(),
    )
    with connect() as db:
        db.execute(
            f"INSERT INTO events({','.join(value)}) VALUES ({','.join('?' for _ in value)})",
            list(value.values()),
        )
        audit(db, "event", value["id"], None, value, "人工录入历史地震")
    return require_event(value["id"])


@router.patch("/api/events/{eid}")
def edit_event(eid: str, data: EventEdit):
    value = data.model_dump(exclude={"version", "reason"})
    with connect() as db:
        row = db.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
        if not row:
            raise HTTPException(404, "事件不存在")
        old = dict(row)
        updated = db.execute(
            f"UPDATE events SET {','.join(k + '=?' for k in value)},version=version+1,updated_at=? WHERE id=? AND version=?",
            [*value.values(), now(), eid, data.version],
        ).rowcount
        if not updated:
            raise HTTPException(409, "事件已被修改，请刷新后重试")
        audit(
            db, "event", eid, old, {**value, "version": data.version + 1}, data.reason
        )
        from ..science.requests import request_updates
        request_updates(db,eid)
    return require_event(eid)


@router.post("/api/events/{eid}/picks")
def add_pick(eid: str, data: PickInput):
    require_event(eid)
    if not one("SELECT id FROM stations WHERE id=?", (data.station_id,)):
        raise HTTPException(422, "台站不存在")
    pid = uuid.uuid4().hex
    with connect() as db:
        if db.execute(
            "SELECT 1 FROM picks WHERE event_id=? AND station_id=? AND phase=? AND time=?",
            (eid, data.station_id, data.phase, data.time),
        ).fetchone():
            raise HTTPException(409, "重复震相")
        db.execute(
            "INSERT INTO picks(id,event_id,station_id,phase,time,method) VALUES (?,?,?,?,?,'manual')",
            (pid, eid, data.station_id, data.phase, data.time),
        )
        db.execute(
            "UPDATE events SET n_picks=n_picks+1,version=version+1,status='candidate',updated_at=? WHERE id=?",
            (now(), eid),
        )
        audit(db, "pick", pid, None, data.model_dump(), data.reason)
        from ..science.requests import request_updates
        request_updates(db,eid)
    return {"id": pid}


@router.patch("/api/picks/{pid}")
def edit_pick(pid: str, data: PickInput):
    if not one("SELECT id FROM stations WHERE id=?", (data.station_id,)):
        raise HTTPException(422, "台站不存在")
    with connect() as db:
        row = db.execute("SELECT * FROM picks WHERE id=?", (pid,)).fetchone()
        if not row:
            raise HTTPException(404, "震相不存在")
        old = dict(row)
        if not db.execute(
            "UPDATE picks SET station_id=?,phase=?,time=?,method='manual',version=version+1 WHERE id=? AND version=?",
            (data.station_id, data.phase, data.time, pid, data.version),
        ).rowcount:
            raise HTTPException(409, "震相已被修改")
        db.execute(
            "UPDATE events SET version=version+1,status='candidate',updated_at=? WHERE id=?",
            (now(), old["event_id"]),
        )
        audit(db, "pick", pid, old, data.model_dump(), data.reason)
        from ..science.requests import request_updates
        request_updates(db,old["event_id"])
    return {"id": pid}


@router.delete("/api/picks/{pid}")
def remove_pick(
    pid: str, version: int, reason: str = Query(min_length=2, max_length=500)
):
    with connect() as db:
        row = db.execute("SELECT * FROM picks WHERE id=?", (pid,)).fetchone()
        if not row:
            raise HTTPException(404, "震相不存在")
        old = dict(row)
        if not db.execute(
            "DELETE FROM picks WHERE id=? AND version=?", (pid, version)
        ).rowcount:
            raise HTTPException(409, "震相已被修改")
        db.execute(
            "UPDATE events SET n_picks=GREATEST(0,n_picks-1),version=version+1,status='candidate' WHERE id=?",
            (old["event_id"],),
        )
        audit(db, "event", old["event_id"], old, None, "删除震相: " + reason)
        from ..science.requests import request_updates
        request_updates(db,old["event_id"])
    return {"deleted": pid}


@router.post("/api/jobs/detect", status_code=202)
def detect_job(data: WindowInput):
    if data.event_id:
        require_event(data.event_id)
    return enqueue("detect", data.model_dump(exclude_unset=True))


@router.post("/api/events/{eid}/relocate", status_code=202)
def relocate_job(eid: str, data: LocationInput):
    require_event(eid)
    return enqueue("relocate", {"event_id": eid, **data.model_dump(exclude_unset=True)})


@router.post("/api/events/{eid}/magnitude", status_code=202)
def magnitude_job(eid: str, data: MagnitudeInput):
    require_event(eid)
    return enqueue("magnitude", {"event_id": eid, **data.model_dump(exclude_none=True)})


@router.post("/api/sync", status_code=202)
def sync_job():
    return enqueue("sync", {})


@router.get("/api/jobs")
def jobs():
    return rows("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 50")


@router.get("/api/jobs/{job_id}")
def job_detail(job_id: str):
    from ..db import one

    job = one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not job:
        raise HTTPException(404, "任务不存在")
    return job


@router.get("/api/settings")
def configuration():
    from ..runtime_settings import refresh, RuntimeConfig

    runtime = refresh()
    from ..storage_policy import publish

    publish(
        runtime["config"]["storage"],
        runtime["revision"],
        configuration=runtime["config"],
    )
    from ..algorithm_contract import engine_status
    from ..deepseek import BROADCAST_MODEL, credential
    from ..location.registry import listing

    return {
        "runtime": runtime,
        "runtime_schema": RuntimeConfig.model_json_schema(),
        "algorithms": engine_status(),
        "location_models": listing(),
        "llm": {
            "model": settings.llm_model,
            "base_url": settings.llm_base_url,
            "context_tokens": min(settings.llm_context_tokens, 7900),
            "output_tokens": min(settings.llm_output_tokens, 1400),
        },
        "cloud_llm": {
            "configured": bool(
                settings.cloud_llm_base_url and settings.cloud_llm_model
            ),
            "base_url": settings.cloud_llm_base_url,
            "model": settings.cloud_llm_model,
        },
        "deepseek": {"configured": bool(credential()), "model": BROADCAST_MODEL},
        "seedlink": settings.seedlink_server,
        "queue_capacity": settings.queue_capacity,
        "retention_days": settings.waveform_retention_days,
        "disk_limit_gb": settings.waveform_disk_limit_gb,
    }


@router.put("/api/settings")
def update_configuration(data: UpdateConfig, request: Request):
    from ..runtime_settings import save

    return save(data, request.state.admin["username"])
