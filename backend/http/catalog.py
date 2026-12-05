"""Catalogue queries, public projections and presentation task submission."""

import asyncio
import csv
import io
import json
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse, JSONResponse
from ..config import settings
from ..db import rows, one, now, state
from .common import require_event
from ..version import VERSION
from ..science.catalog_filter import QualityFilter, TypeFilter, clause

router = APIRouter()


def public_event(event):
    result = dict(event)
    # Public catalogue retains scientific provenance, never worker paths or payloads.
    provenance = json.loads(result.get("provenance") or "{}")
    result["provenance"] = json.dumps(
        {
            k: provenance[k]
            for k in (
                "qc",
                "skill_revision",
                "model_sha256",
                "velocity",
                "url",
                "provider",
                "fetched_at",
            )
            if k in provenance
        }
    )
    if "alternate_reports" in result:
        result["alternate_reports"] = [
            public_event(e) for e in result["alternate_reports"]
        ]
    return result


def public_status(value):
    if not value:
        return value
    return {
        k: value[k]
        for k in (
            "ok",
            "heartbeat",
            "fetched_at",
            "count",
            "events",
            "received",
            "connected",
            "online",
            "subscribed",
            "cycle_seconds",
            "picks",
            "lagging",
        )
        if k in value
    }


def worker_status():
    from ..liveness import read, expired

    result = public_status(state("worker")) or {}
    lease = read("worker")
    if lease is not None:
        active = not expired(lease, lease.get("pid"))
        # Stateless workers publish progress leases, including during long jobs.
        # Their legacy database heartbeat is no longer the liveness authority.
        result.update(ok=active, heartbeat=now() if active else None)
    return result or None


@router.get("/api/health")
def health():
    return {"status": "ok", "time": now(), "version": VERSION}


@router.get("/api/ready")
def readiness():
    from ..health import ready

    try:
        return ready()
    except Exception:
        return JSONResponse({"status": "unavailable"}, status_code=503)


@router.get("/api/admin/health")
def services_health():
    from ..health import snapshot

    return snapshot()


@router.get("/api/overview")
def overview(request: Request):
    captured, collector = request.app.state.capture_status.snapshot
    stations = station_inventory(captured)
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
        "edge": public_status(
            state(
                "edge:" + settings.node_id
                if settings.stream_cluster_enabled
                else "edge"
            )
        ),
        "npu": public_status(
            state(
                "npu:" + settings.node_id if settings.stream_cluster_enabled else "npu"
            )
        ),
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
            "catalog": public_status(state("source:catalog")),
            "cenc": public_status(state("source:cenc")),
            "stations": public_status(state("source:stations")),
        },
        "collector": public_status(collector if settings.capture_spool else state("collector")),
        "worker": worker_status(),
        "time": now(),
    }


@router.get("/api/admin/diagnostics")
def diagnostics(limit: int = Query(100, ge=1, le=200)):
    from ..diagnostics import recent

    return recent(limit)


@router.get("/api/system/profile")
def system_profile():
    from ..runtime_settings import snapshot

    config = snapshot()["config"]
    picking, association, location = (
        config[name] for name in ("picking", "association", "location")
    )
    edge = state("edge:" + settings.node_id if settings.stream_cluster_enabled else "edge") or {}
    bayesian = location["method"] == "bayes"
    model_id = location[location["coordinate_mode"] + "_model_id"]
    model = (state("location:model:" + model_id) or {}) if bayesian and model_id else {}
    layered = model.get("contract", {}).get("layer_profile") == "iasp91-crust-mantle-v1"
    return {
        "time": now(),
        "algorithms": {
            "picker": {
                "name": "PNSN v3",
                "window_samples": picking["window_samples"],
                "step_samples": picking["step_samples"],
                "batch_size": picking["batch_size"],
                "sampling_mode": picking["sampling_mode"],
                "sample_rate_hz": picking["sample_rate_hz"],
            },
            "association": {
                "name": "Python REAL",
                "window_seconds": association["event_window_s"],
                "min_phases": association["min_total"],
            },
            "location": {
                "name": "SeismicX Location" if bayesian else "走时网格定位",
                "coordinate_mode": location["coordinate_mode"] if bayesian else "geographic",
                "medium": "IASP91 区域层状介质" if layered else None,
                "device": location["device"].upper() if bayesian else "CPU",
            },
            "magnitude": {"name": "SeismicX ML · DD1", "automatic": config["magnitude"]["auto_enabled"]},
        },
        "performance": {
            **{key: edge.get(key) for key in (
                "processed_stations", "windows", "backlog_windows", "picks", "cycle_seconds",
                "input_lag_p95_seconds", "heartbeat",
            )},
            "active": settings.edge_enabled,
        },
    }


@router.get("/api/broadcast/feed")
def broadcast_feed(after: int | None = Query(None, ge=0)):
    from ..broadcast_feed_store import feed

    result = feed(after)
    result["events"] = [public_event(e) for e in result["events"]]
    result["notices"] = [public_event(e) for e in result["notices"]]
    result["sources"] = {k: public_status(v) for k, v in result["sources"].items()}
    return result


@router.get("/api/broadcast/events/{eid}/brief")
@router.post("/api/broadcast/events/{eid}/brief")
async def broadcast_brief(eid: str, request: Request):
    event = require_event(eid)
    return await request.app.state.briefs.brief(event, request.method == "POST")


@router.get("/api/broadcast/events/{eid}/literature")
async def event_literature(eid: str, request: Request):
    event = await asyncio.to_thread(require_event, eid)
    return await request.app.state.event_literature.get(event)


@router.get("/api/stations")
def list_stations(request: Request):
    return station_inventory(request.app.state.capture_status.snapshot[0])


def station_inventory(captured):
    result = rows("SELECT * FROM stations ORDER BY enabled DESC,network,station")
    clock = datetime.now(timezone.utc)
    for s in result:
        live = captured.get(s["id"])
        if live and live["last_received"] > (s["last_received"] or ""):
            s.update(live)
        s["error"] = "采集暂不可用" if s["error"] else None
        delta = (
            (
                clock - datetime.fromisoformat(s["last_sample"].replace("Z", "+00:00"))
            ).total_seconds()
            if s["last_sample"]
            else None
        )
        future = delta is not None and delta < -30
        s["latency_s"] = max(0, delta) if delta is not None and not future else None
        if future:
            s["error"] = "采样时间超前，请检查台站时钟"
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


@router.get("/api/events")
def list_events(
    q: str = "",
    source: str = "all",
    status: str = "all",
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    monitored: bool = False,
    quality: QualityFilter = "all",
    event_type: TypeFilter = "all",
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
    extra, criteria = clause(quality, event_type)
    sql += extra
    values.extend(criteria)
    total = one("SELECT COUNT(*) AS n FROM (" + sql + ")", values)["n"]
    return {
        "items": [
            public_event(e)
            for e in rows(
                sql + " ORDER BY origin_time DESC LIMIT ? OFFSET ?",
                [*values, limit, offset],
            )
        ],
        "total": total,
    }


@router.get("/api/catalog/export")
def export_catalog(
    format: str = "csv",
    source: str = "all",
    status: str = "all",
    q: str = "",
    monitored: bool = False,
    quality: QualityFilter = "all",
    event_type: TypeFilter = "all",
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
    extra, criteria = clause(quality, event_type)
    sql += extra
    params.extend(criteria)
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


@router.get("/api/events/{eid}")
def event_detail(eid: str, request: Request):
    event = (
        require_event(eid) if request.state.admin else public_event(require_event(eid))
    )
    event["picks"] = rows("SELECT * FROM picks WHERE event_id=? ORDER BY time", (eid,))
    event["audit"] = rows(
        "SELECT * FROM audit WHERE entity_id=? OR entity_id IN (SELECT id FROM picks WHERE event_id=?) ORDER BY id DESC LIMIT 100",
        (eid, eid),
    )
    if not request.state.admin:
        event["audit"] = []
        for pick in event["picks"]:
            pick.pop("waveform_path", None)
    from obspy.geodetics import gps2dist_azimuth

    nearby = station_inventory(request.app.state.capture_status.snapshot[0])
    for s in nearby:
        s["distance_km"] = (
            gps2dist_azimuth(
                event["latitude"], event["longitude"], s["latitude"], s["longitude"]
            )[0]
            / 1000
        )
    ordered = sorted(nearby, key=lambda s: s["distance_km"])
    picked = {p["station_id"] for p in event["picks"]}
    event["stations"] = [
        s for i, s in enumerate(ordered) if i < 32 or s["id"] in picked
    ]
    from ..science.requests import detail

    event["science"] = detail(eid, public=not bool(request.state.admin))
    return event


@router.get("/api/edge/status")
def edge_status():
    import shutil

    disk = shutil.disk_usage(settings.data_dir)
    from ..runtime_settings import snapshot

    from ..edge.cluster_status import snapshot as cluster_snapshot

    picking = snapshot()["config"]["picking"]
    return {
        "platform_name": settings.platform_name,
        "enabled": settings.edge_enabled,
        "backend": settings.inference_backend,
        "cluster": cluster_snapshot(),
        "edge": state(
            "edge:" + settings.node_id if settings.stream_cluster_enabled else "edge"
        ),
        "association": state(
            "edge-association:" + settings.node_id
            if settings.stream_cluster_enabled
            else "edge-association"
        ),
        "npu": state(
            "npu:" + settings.node_id if settings.stream_cluster_enabled else "npu"
        ),
        "llm": state("llm"),
        "benchmark": state("edge-benchmark"),
        "max_stations": settings.stream_station_capacity or settings.edge_max_stations,
        "interval_seconds": settings.edge_interval_seconds,
        "window_seconds": settings.edge_window_seconds,
        "disk_free_gb": round(disk.free / 1024**3, 2),
        "picking": {
            **picking,
            "training_sample_rate_hz": 100,
            "overlap_samples": picking["window_samples"] - picking["step_samples"],
        },
        "recent_picks": rows(
            "SELECT * FROM realtime_picks ORDER BY time DESC LIMIT 50"
        ),
    }


@router.get("/api/stream")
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


@router.get("/api/admin/docs", include_in_schema=False)
def api_documentation():
    from .docs import documentation

    return documentation()


@router.get("/api/admin/openapi.json", include_in_schema=False)
def api_schema():
    from .docs import contract

    return contract()


@router.get("/api/admin/monitoring")
async def monitoring():
    """Fixed, read-only monitoring targets; no generic proxy or externally reachable ports."""
    import httpx
    from ..config import settings

    async def read(url, path):
        try:
            async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
                response = await client.get(url + path)
                response.raise_for_status()
                return response.json()
        except Exception:
            return None

    prometheus, alertmanager = await asyncio.gather(
        read(settings.prometheus_url, "/api/v1/alerts"),
        read(settings.alertmanager_url, "/api/v2/alerts"),
    )
    return {
        "prometheus_up": prometheus is not None,
        "alertmanager_up": alertmanager is not None,
        "alerts": (prometheus or {}).get("data", {}).get("alerts", []),
        "active_count": len(alertmanager or []),
        "notification": "dashboard-only",
        "time": now(),
    }


@router.get("/api/admin/pipeline")
def pipeline_status():
    from ..pipeline_status import snapshot

    return snapshot()
