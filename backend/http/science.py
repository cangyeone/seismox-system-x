"""Authenticated science commands. No numerical/model imports at service startup."""

import json
from typing import Literal
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from ..db import connect, rows, one, audit, now
from ..jobs import enqueue
from ..runtime_settings import snapshot

router = APIRouter()


class VersionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1)


class LabelInput(VersionInput):
    label: Literal["unknown", "earthquake", "blast", "noise", "landslide", "other"]
    reason: str = Field(min_length=2, max_length=500)


class DatasetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_events: int = Field(100, ge=1, le=200)


class TrainInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_id: str = Field(pattern=r"^dataset-[a-f0-9]{20}$")
    target: Literal["refinement", "classification"]
    epochs: int = Field(10, ge=1, le=50)


@router.get("/api/science")
def science_status():
    from ..science.models import listing
    from ..hot_waveforms import status

    return {
        "models": listing(),
        "hot_waveforms": status(),
        "pending": rows(
            "SELECT kind,count(*) AS count FROM science_requests GROUP BY kind"
        ),
    }


@router.post("/api/events/{eid}/science/{kind}", status_code=202)
def science_job(eid: str, kind: Literal["quality", "refine"], data: VersionInput):
    event = one("SELECT version,status FROM events WHERE id=?", (eid,))
    if not event:
        raise HTTPException(404, "事件不存在")
    if event["version"] != data.version:
        raise HTTPException(409, "事件版本已变化")
    if kind == "refine" and event["status"] != "candidate":
        raise HTTPException(
            422, "精修只处理候选事件，已复核事件先由人工决定是否重新打开"
        )
    return enqueue(
        kind, {"event_id": eid, "version": data.version, "_configuration": snapshot()}
    )


@router.put("/api/events/{eid}/science/label")
def label_event(eid: str, data: LabelInput, request: Request):
    with connect() as con:
        from ..adapters.database import dialect
        from ..db import transaction_lock

        transaction_lock(con, "event-science:" + eid)
        event = con.execute(
            "SELECT * FROM events WHERE id=?"
            + (" FOR UPDATE" if dialect(con).distributed else ""),
            (eid,),
        ).fetchone()
        if not event:
            raise HTTPException(404, "事件不存在")
        if event["version"] != data.version:
            raise HTTPException(409, "事件版本已变化")
        old = con.execute(
            "SELECT * FROM event_labels WHERE event_id=?", (eid,)
        ).fetchone()
        version = data.version + 1
        con.execute(
            "UPDATE events SET version=?,updated_at=? WHERE id=? AND version=?",
            (version, now(), eid, data.version),
        )
        actor = request.state.admin["username"]
        con.execute(
            "INSERT INTO event_labels VALUES (?,?,?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET event_version=excluded.event_version,label=excluded.label,reason=excluded.reason,actor=excluded.actor,created_at=excluded.created_at",
            (eid, version, data.label, data.reason, actor, now()),
        )
        audit(
            con,
            "event-label",
            eid,
            dict(old) if old else None,
            data.model_dump(),
            data.reason,
        )
        from ..science.requests import request_updates

        request_updates(con, eid)
    return {"label": data.label, "event_version": version}


@router.get("/api/science/datasets")
def science_datasets():
    return {
        "items": [
            {**r, "summary": json.loads(r["summary"])}
            for r in rows(
                "SELECT id,summary,created_at FROM training_datasets ORDER BY created_at DESC LIMIT 100"
            )
        ]
    }


@router.post("/api/science/datasets", status_code=202)
def export_dataset(data: DatasetInput):
    return enqueue("dataset", data.model_dump())


@router.post("/api/science/train", status_code=202)
def train_science(data: TrainInput):
    if not one("SELECT id FROM training_datasets WHERE id=?", (data.dataset_id,)):
        raise HTTPException(404, "数据集不存在")
    return enqueue("train", data.model_dump())


@router.post("/api/science/models/{mid}/approve")
def approve_science_model(mid: str, request: Request):
    from ..science.models import resolve
    from ..storage_refs import read_bytes

    found = one("SELECT target FROM science_models WHERE id=?", (mid,))
    if not found:
        raise HTTPException(404, "模型不存在")
    try:
        candidate, _ = resolve(mid, found["target"], approved=False)
        read_bytes(candidate["artifact"])
    except (ValueError, OSError) as exc:
        raise HTTPException(422, "模型证据或预处理契约无效，不能批准") from exc
    with connect() as con:
        row = con.execute("SELECT * FROM science_models WHERE id=?", (mid,)).fetchone()
        if not row:
            raise HTTPException(404, "模型不存在")
        manifest = json.loads(row["manifest"])
        if not manifest.get("metrics", {}).get("approval_eligible"):
            raise HTTPException(422, "模型未达到独立验证门槛，不能批准上线")
        con.execute("UPDATE science_models SET status='approved' WHERE id=?", (mid,))
        audit(
            con,
            "science-model",
            mid,
            {"status": row["status"]},
            {"status": "approved"},
            "批准模型：" + request.state.admin["username"],
        )
    return {"id": mid, "status": "approved", "activated": False}
