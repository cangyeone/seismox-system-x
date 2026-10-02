import asyncio
import csv
import io
import json
import secrets
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from .config import settings, ROOT
from .db import init_db, connect, rows, one, now, state, audit
from .schemas import (
    EventInput,
    EventEdit,
    StationInput,
    PickInput,
    WindowInput,
    AnalysisInput,
    LocationInput,
    MagnitudeInput,
)
from .worker import enqueue


async def periodic():
    from .sources import sync_stations

    while True:
        try:
            result = await asyncio.to_thread(sync_stations)
            state("source:stations", {"ok": True, **result})
        except Exception as exc:
            state(
                "source:stations",
                {"ok": False, "error": str(exc)[:200], "fetched_at": now()},
            )
        await asyncio.sleep(max(300, settings.sync_seconds))


@asynccontextmanager
async def lifespan(app):
    init_db()
    from .broadcast import BroadcastService
    from .broadcast_feeds import run_feeds

    app.state.broadcast = BroadcastService()
    app.state.broadcast.start()
    tasks = (
        [asyncio.create_task(periodic()), asyncio.create_task(run_feeds())]
        if settings.auto_sync
        else []
    )
    yield
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await app.state.broadcast.stop()


app = FastAPI(title="SeismicX 自动编目平台", version="2.0.0", lifespan=lifespan)


@app.middleware("http")
async def authenticate(request: Request, call_next):
    if (
        settings.api_token
        and request.url.path.startswith("/api/")
        and request.url.path != "/api/health"
    ):
        if not secrets.compare_digest(
            request.headers.get("authorization", ""), "Bearer " + settings.api_token
        ):
            return JSONResponse({"detail": "需要有效的 API 访问令牌"}, status_code=401)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.exception_handler(ValueError)
async def value_error(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=422)


def require_event(eid):
    event = one("SELECT * FROM events WHERE id=?", (eid,))
    if not event:
        raise HTTPException(404, "事件不存在")
    return event


@app.get("/api/health")
def health():
    return {"status": "ok", "time": now(), "version": "2.0.0"}


@app.get("/api/overview")
def overview():
    stations = list_stations()
    from datetime import timedelta

    cutoff = (
        (datetime.now(timezone.utc) - timedelta(days=1))
        .isoformat()
        .replace("+00:00", "Z")
    )
    latency = [
        s["latency_s"] for s in stations if s["latency_s"] is not None and s["enabled"]
    ]
    return {
        "platform_name": settings.platform_name,
        "edge": state("edge"),
        "npu": state("npu"),
        "stations": len(stations),
        "enabled": sum(s["enabled"] for s in stations),
        "online": sum(s["status"] == "online" for s in stations),
        "events_24h": one(
            "SELECT count(*) AS n FROM events WHERE origin_time>=? AND status!='rejected'",
            (cutoff,),
        )["n"],
        "candidates": one("SELECT count(*) AS n FROM events WHERE status='candidate'")[
            "n"
        ],
        "latency_s": sorted(latency)[len(latency) // 2] if latency else None,
        "sources": {
            "catalog": state("source:catalog"),
            "cenc": state("source:cenc"),
            "stations": state("source:stations"),
        },
        "collector": state("collector"),
        "worker": state("worker"),
        "time": now(),
    }


@app.get("/api/broadcast/feed")
def broadcast_feed(after: int | None = Query(None, ge=0)):
    from .broadcast_feeds import feed

    return feed(after)


@app.get("/api/broadcast/events/{eid}/brief")
@app.post("/api/broadcast/events/{eid}/brief")
async def broadcast_brief(eid: str, request: Request):
    event = require_event(eid)
    return await request.app.state.broadcast.brief(event, request.method == "POST")


@app.get("/api/broadcast/events/{eid}/waves")
@app.post("/api/broadcast/events/{eid}/waves")
async def broadcast_waves(eid: str, request: Request):
    event = require_event(eid)
    return request.app.state.broadcast.waves(event, request.method == "POST")


@app.get("/api/stations")
def list_stations():
    result = rows("SELECT * FROM stations ORDER BY enabled DESC,network,station")
    for s in result:
        s["latency_s"] = (
            max(
                0,
                (
                    datetime.now(timezone.utc)
                    - datetime.fromisoformat(s["last_sample"].replace("Z", "+00:00"))
                ).total_seconds(),
            )
            if s["last_sample"]
            else None
        )
        s["status"] = (
            "disabled"
            if not s["enabled"]
            else "online"
            if s["latency_s"] is not None and s["latency_s"] < 180
            else "stale"
            if s["last_sample"]
            else "waiting"
        )
    return result


@app.post("/api/stations")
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


@app.patch("/api/stations/{sid}")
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


@app.get("/api/events")
def list_events(
    q: str = "",
    source: str = "all",
    status: str = "all",
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    monitored: bool = False,
):
    sql, values = "SELECT * FROM events WHERE 1=1", []
    if q:
        sql += " AND (place LIKE ? OR id LIKE ?)"
        values.extend([f"%{q}%", f"%{q}%"])
    if source != "all":
        sql += " AND source=?"
        values.append(source)
    if status != "all":
        sql += " AND status=?"
        values.append(status)
    if monitored:
        sql += " AND monitored=1"
    total = one("SELECT COUNT(*) AS n FROM (" + sql + ")", values)["n"]
    return {
        "items": rows(
            sql + " ORDER BY origin_time DESC LIMIT ? OFFSET ?",
            [*values, limit, offset],
        ),
        "total": total,
    }


@app.get("/api/catalog/export")
def export_catalog(
    format: str = "csv",
    source: str = "all",
    status: str = "all",
    q: str = "",
    monitored: bool = False,
):
    if format not in ("csv", "quakeml"):
        raise HTTPException(422, "格式必须是 csv 或 quakeml")
    sql, params = "SELECT * FROM events WHERE 1=1", []
    if source != "all":
        sql += " AND source=?"
        params.append(source)
    if status != "all":
        sql += " AND status=?"
        params.append(status)
    if q:
        sql += " AND (place LIKE ? OR id LIKE ?)"
        params.extend([f"%{q}%", f"%{q}%"])
    if monitored:
        sql += " AND monitored=1"
    events = rows(sql + " ORDER BY origin_time", params)
    if format == "csv":
        fields = [
            "id",
            "origin_time",
            "latitude",
            "longitude",
            "depth_km",
            "magnitude",
            "magnitude_type",
            "source",
            "status",
            "rms",
            "n_picks",
            "method",
            "velocity_model",
            "version",
            "notes",
        ]

        def generate():
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            yield "\ufeff" + buf.getvalue()
            for event in events:
                # Prevent spreadsheet formula execution in user-supplied labels.
                safe = {
                    k: (
                        "'" + v
                        if isinstance(v, str) and v.startswith(("=", "+", "-", "@"))
                        else v
                    )
                    for k, v in event.items()
                }
                buf.seek(0)
                buf.truncate(0)
                writer.writerow(safe)
                yield buf.getvalue()

        return StreamingResponse(
            generate(),
            media_type="text/csv",
            headers={
                "Content-Disposition": "attachment; filename=seismicx-catalog.csv"
            },
        )
    from obspy import UTCDateTime
    from obspy.core.event import (
        Catalog,
        Event,
        Origin,
        Magnitude,
        Comment,
        Pick,
        WaveformStreamID,
    )

    catalog = Catalog()
    for e in events:
        origin = Origin(
            time=UTCDateTime(e["origin_time"]),
            latitude=e["latitude"],
            longitude=e["longitude"],
            depth=e["depth_km"] * 1000,
        )
        event = Event(
            origins=[origin],
            comments=[
                Comment(
                    text=f"id={e['id']}; source={e['source']}; status={e['status']}; method={e['method']}"
                )
            ],
        )
        if e["magnitude"] is not None:
            event.magnitudes = [
                Magnitude(mag=e["magnitude"], magnitude_type=e["magnitude_type"])
            ]
        for p in rows("SELECT * FROM picks WHERE event_id=?", (e["id"],)):
            parts = p["station_id"].split(".")
            event.picks.append(
                Pick(
                    time=UTCDateTime(p["time"]),
                    phase_hint=p["phase"],
                    waveform_id=WaveformStreamID(
                        network_code=parts[0],
                        station_code=parts[1],
                        location_code=parts[2] if len(parts) > 2 else "",
                    ),
                )
            )
        catalog.append(event)
    buffer = io.BytesIO()
    catalog.write(buffer, format="QUAKEML")
    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="application/xml",
        headers={"Content-Disposition": "attachment; filename=seismicx-catalog.xml"},
    )


@app.post("/api/events")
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


@app.get("/api/events/{eid}")
def event_detail(eid: str):
    event = require_event(eid)
    event["picks"] = rows("SELECT * FROM picks WHERE event_id=? ORDER BY time", (eid,))
    event["audit"] = rows(
        "SELECT * FROM audit WHERE entity_id=? OR entity_id IN (SELECT id FROM picks WHERE event_id=?) ORDER BY id DESC LIMIT 100",
        (eid, eid),
    )
    from obspy.geodetics import gps2dist_azimuth

    nearby = list_stations()
    for s in nearby:
        s["distance_km"] = (
            gps2dist_azimuth(
                event["latitude"], event["longitude"], s["latitude"], s["longitude"]
            )[0]
            / 1000
        )
    event["stations"] = sorted(nearby, key=lambda s: s["distance_km"])[:32]
    return event


@app.patch("/api/events/{eid}")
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
    return require_event(eid)


@app.post("/api/events/{eid}/picks")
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
    return {"id": pid}


@app.patch("/api/picks/{pid}")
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
    return {"id": pid}


@app.delete("/api/picks/{pid}")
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
            "UPDATE events SET n_picks=MAX(0,n_picks-1),version=version+1,status='candidate' WHERE id=?",
            (old["event_id"],),
        )
        audit(db, "event", old["event_id"], old, None, "删除震相: " + reason)
    return {"deleted": pid}


@app.get("/api/waveforms/{sid}")
def waveform(sid: str, start: str, end: str):
    from .sources import waveforms_view

    station = one("SELECT * FROM stations WHERE id=?", (sid,))
    if not station:
        raise HTTPException(404, "台站不存在")
    window = WindowInput(start=start, end=end, station_ids=[sid])
    try:
        return waveforms_view(station, window.start, window.end)
    except Exception as exc:
        raise HTTPException(502, "真实波形读取失败：" + str(exc)[:350]) from exc


@app.post("/api/jobs/detect", status_code=202)
def detect_job(data: WindowInput):
    if data.event_id:
        require_event(data.event_id)
    return enqueue("detect", data.model_dump())


@app.post("/api/events/{eid}/relocate", status_code=202)
def relocate_job(eid: str, data: LocationInput):
    require_event(eid)
    if data.vs >= data.vp:
        raise ValueError("Vs 必须小于 Vp")
    return enqueue("relocate", {"event_id": eid, **data.model_dump()})


@app.post("/api/events/{eid}/magnitude", status_code=202)
def magnitude_job(eid: str, data: MagnitudeInput):
    require_event(eid)
    return enqueue("magnitude", {"event_id": eid, **data.model_dump()})


@app.post("/api/sync", status_code=202)
def sync_job():
    return enqueue("sync", {})


@app.get("/api/jobs")
def jobs():
    return rows("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 50")


@app.get("/api/settings")
def configuration():
    from .algorithms import engine_status

    return {
        "algorithms": engine_status(),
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
        "seedlink": settings.seedlink_server,
        "queue_capacity": settings.queue_capacity,
        "retention_days": settings.waveform_retention_days,
        "disk_limit_gb": settings.waveform_disk_limit_gb,
    }


@app.get("/api/edge/status")
def edge_status():
    import shutil

    disk = shutil.disk_usage(settings.data_dir)
    return {
        "platform_name": settings.platform_name,
        "enabled": settings.edge_enabled,
        "backend": settings.inference_backend,
        "edge": state("edge"),
        "npu": state("npu"),
        "llm": state("llm"),
        "benchmark": state("edge-benchmark"),
        "max_stations": settings.edge_max_stations,
        "interval_seconds": settings.edge_interval_seconds,
        "window_seconds": settings.edge_window_seconds,
        "disk_free_gb": round(disk.free / 1024**3, 2),
        "recent_picks": rows(
            "SELECT * FROM realtime_picks ORDER BY time DESC LIMIT 50"
        ),
    }


@app.post("/api/analysis")
async def analysis(data: AnalysisInput):
    from .analysis import analyze

    try:
        return await analyze(data)
    except ValueError:
        raise
    except Exception as exc:
        raise HTTPException(
            502, "模型服务不可用；统计分析仍可使用。" + str(exc)[:200]
        ) from exc


@app.get("/api/stream")
async def stream():
    async def events():
        while True:
            yield (
                "event: status\ndata: "
                + json.dumps(await asyncio.to_thread(overview))
                + "\n\n"
            )
            await asyncio.sleep(5)

    return StreamingResponse(
        events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
    )


if (ROOT / "dist/assets").is_dir():
    app.mount("/assets", StaticFiles(directory=ROOT / "dist/assets"), name="assets")


@app.get("/world.geojson")
def world():
    return FileResponse(ROOT / "public/world.geojson")


@app.get("/plates.geojson")
def plates():
    return FileResponse(ROOT / "public/plates.geojson")


@app.get("/")
def index():
    if (ROOT / "dist/index.html").exists():
        return FileResponse(ROOT / "dist/index.html")
    return {"message": "运行 npm run dev 或 npm run build 打开工作台", "docs": "/docs"}
