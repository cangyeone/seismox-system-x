"""Independent durable ML work: region gating, immutable inputs, skill execution, QC."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
import hashlib
import json
from statistics import median
from .db import connect, one, rows, state, now, audit, transaction_lock
from .job_leases import fence, workdir, LeaseLost
from .magnitude_config import Magnitude
from .algorithm_contract import SKILL_REVISION


def request(data, *, event=None, configuration=None):
    from .runtime_settings import snapshot

    event = event or one("SELECT * FROM events WHERE id=?", (data["event_id"],))
    if not event:
        raise ValueError("事件不存在")
    config = configuration or snapshot()
    policy = Magnitude.model_validate(config["config"].get("magnitude", {}))
    if data.get("region"):
        policy.region = data["region"]
    policy = Magnitude.model_validate(policy.model_dump())
    if not policy.region:
        raise ValueError("请在后台或本次任务中选择 ML 区域曲线")
    return {
        "event_id": event["id"],
        "event_version": event["version"],
        "_magnitude": policy.model_dump(),
        "configuration_revision": config["revision"],
        "_inventory": state("magnitude:inventory"),
        "automatic": bool(data.get("automatic", False)),
    }


def after_location(db, event_id, configuration):
    """Same transaction as the location; queue pressure cannot roll back a catalog."""
    policy = Magnitude.model_validate(configuration["config"].get("magnitude", {}))
    if not policy.auto_enabled:
        return
    event = dict(db.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone())
    if not policy.contains(event) or event["status"] != "candidate":
        return
    # No nested DB connection while holding the catalog write transaction.
    found = db.execute(
        "SELECT value FROM state WHERE key='magnitude:inventory'"
    ).fetchone()
    payload = {
        "event_id": event_id,
        "event_version": event["version"],
        "_magnitude": policy.model_dump(),
        "configuration_revision": configuration["revision"],
        "_inventory": json.loads(found[0]) if found else None,
        "automatic": True,
    }
    key = (
        "magnitude:pending:"
        + hashlib.sha256(f"{event_id}:{event['version']}".encode()).hexdigest()
    )
    db.execute(
        "INSERT INTO state VALUES (?,?) ON CONFLICT DO NOTHING",
        (key, json.dumps(payload)),
    )


def dispatch():
    from .jobs import enqueue_in_transaction
    from .config import settings

    count = 0
    with connect() as db:
        transaction_lock(db, "jobs")
        for item in db.execute(
            "SELECT key,value FROM state WHERE key LIKE 'magnitude:pending:%' ORDER BY key LIMIT 32"
        ).fetchall():
            if (
                db.execute(
                    "SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')"
                ).fetchone()[0]
                >= settings.queue_capacity
            ):
                break
            payload = json.loads(item["value"])
            event = db.execute(
                "SELECT version,status FROM events WHERE id=?", (payload["event_id"],)
            ).fetchone()
            if (
                event
                and event["version"] == payload["event_version"]
                and event["status"] == "candidate"
            ):
                enqueue_in_transaction(
                    db, "magnitude", payload, "ml-" + item["key"].split(":")[-1][:32]
                )
                count += 1
            db.execute("DELETE FROM state WHERE key=?", (item["key"],))
    return count


def aggregate(station_rows, policy):
    from .algorithms import number

    good, rejected, seen = [], [], set()
    for row in station_rows:
        item = dict(row)
        value = number(row.get("ml"))
        sid = row.get("station_id", "")
        identity = tuple(sid.split(".")[:2])
        if identity in seen:
            item["reason"] = "同一物理台站重复结果"
        elif (
            row.get("quality") != "seedtools_response_simulated_um"
            or value is None
            or not -3 <= value <= 10
        ):
            item["reason"] = "无有效响应标定 ML"
        elif policy.require_two_horizontals and any(
            (number(row.get(k)) or 0) <= 0 for k in ("max_amp_e_um", "max_amp_n_um")
        ):
            item["reason"] = "缺少有效双水平分量振幅"
        elif (number(row.get("distance_km")) or 0) > policy.max_distance_km:
            item["reason"] = "超出最大震中距"
        else:
            item["ml"] = value
            good.append(item)
            seen.add(identity)
            continue
        rejected.append(item)
    if good:
        center = median(r["ml"] for r in good)
        retained = []
        for row in good:
            if abs(row["ml"] - center) > policy.max_station_deviation:
                rejected.append({**row, "reason": "偏离台站 ML 中位数超过阈值"})
            else:
                retained.append(row)
        good = retained
    value = median(r["ml"] for r in good) if len(good) >= policy.min_stations else None
    return value, good, rejected


def calculate(job_id, data, progress, *, run_skill):
    from obspy import Inventory
    from obspy.geodetics import gps2dist_azimuth
    from .algorithms import write_csv, read_csv
    from .magnitude_io import prepare_station
    from .storage_refs import put_file
    from .magnitude_runner import ADAPTER, SCRIPT_SHA256

    event = one("SELECT * FROM events WHERE id=?", (data["event_id"],))
    if not event:
        raise ValueError("事件已删除")
    prior = json.loads(event["provenance"] or "{}").get("magnitude")
    if isinstance(prior, dict) and prior.get("run") == job_id:
        return {
            "event": event["id"],
            "message": "该任务已提交结果，恢复时未重复修改目录",
            "calculation": prior,
        }
    if "_magnitude" not in data:  # pre-upgrade jobs
        data = request(data, event=event)
    if event["version"] != data["event_version"]:
        return {
            "event": event["id"],
            "message": "事件已更新，过期震级任务未执行",
            "status": "stale",
        }
    policy = Magnitude.model_validate(data["_magnitude"])
    if not policy.region:
        raise ValueError("未选择 ML 区域曲线")
    work = workdir(job_id)
    work.mkdir(parents=True, exist_ok=True)
    picks = rows(
        "SELECT * FROM picks WHERE event_id=? ORDER BY time,id", (event["id"],)
    )
    grouped = {}
    for p in picks:
        grouped.setdefault(p["station_id"], []).append(p)
    stations, failures, seen = [], [], set()
    for sid, group in sorted(grouped.items()):
        if not any(p["phase"].startswith("S") for p in group):
            failures.append({"station_id": sid, "reason": "没有 S 震相"})
            continue
        station = one("SELECT * FROM stations WHERE id=?", (sid,))
        if not station:
            failures.append({"station_id": sid, "reason": "台站信息不存在"})
            continue
        identity = (station["network"], station["station"])
        if identity in seen:
            failures.append({"station_id": sid, "reason": "同一物理台站仅计一次"})
            continue
        seen.add(identity)
        distance = (
            gps2dist_azimuth(
                event["latitude"],
                event["longitude"],
                station["latitude"],
                station["longitude"],
            )[0]
            / 1000
        )
        if distance > policy.max_distance_km:
            failures.append({"station_id": sid, "reason": "超出配置的最大震中距"})
        else:
            stations.append((distance, station))
    stations.sort(key=lambda s: (s[0], s[1]["id"]))
    failures.extend(
        {"station_id": s["id"], "reason": "超过单事件台站预算"}
        for _, s in stations[policy.max_stations :]
    )
    stations = stations[: policy.max_stations]
    prepared = []
    progress("震级独立任务：读取 S 波窗与事件时段仪器响应")
    if stations:
        from .edge.picker import skill_module

        skill_module()  # initialize once before concurrent evidence preparation
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {
            pool.submit(
                copy_context().run,
                prepare_station,
                s,
                grouped[s["id"]],
                event,
                policy,
                work,
                data.get("_inventory"),
            ): s
            for _, s in stations
        }
        for future in as_completed(futures):
            try:
                prepared.append(future.result())
            except LeaseLost:
                raise
            except Exception as exc:
                failures.append(
                    {"station_id": futures[future]["id"], "reason": str(exc)[:240]}
                )
    prepared.sort(key=lambda p: p["station"]["station_id"])
    station_rows = []
    if prepared:
        inventory = Inventory([], source="SeismicX magnitude evidence")
        # Duplicate response channels are avoided by selecting only the actual stream.
        for p in prepared:
            s = p["station"]
            inventory += p["inventory"].select(
                network=s["network"], station=s["station"], location=s["location"]
            )
        inventory.write(str(work / "stations.xml"), format="STATIONXML")
        write_csv(work / "stations.csv", [p["station"] for p in prepared])
        write_csv(work / "picks.csv", [p["pick"] for p in prepared])
        write_csv(work / "events.csv", [{**event, "event_id": event["id"]}])
        progress("SeismicX skill：DD1 响应校正、水平振幅与区域 ML")
        run_skill(
            [
                "magnitude-ml",
                "-e",
                work / "events.csv",
                "-p",
                work / "picks.csv",
                "-s",
                work / "stations.csv",
                "--inventory",
                work / "stations.xml",
                "--ml-method",
                "seedtools-dd1",
                "--region",
                policy.region,
                "--freqmin",
                policy.freqmin,
                "--freqmax",
                policy.freqmax,
                "--pre-filt",
                policy.pre_filt_f1,
                policy.pre_filt_f2,
                policy.pre_filt_f3,
                policy.pre_filt_f4,
                "--response-water-level",
                policy.response_water_level,
                "-o",
                work / "events-ml.csv",
                "--station-output",
                work / "station-ml.csv",
            ],
            work,
        )
        path = work / "station-ml.csv"
        station_rows = read_csv(path) if path.exists() and path.stat().st_size else []
        returned = {r["station_id"] for r in station_rows}
        failures.extend(
            {
                "station_id": p["station"]["station_id"],
                "reason": "skill 未产出有效周期或振幅",
            }
            for p in prepared
            if p["station"]["station_id"] not in returned
        )
    value, accepted, rejected = aggregate(station_rows, policy)
    # Keep complete response, waveform and station diagnostics as portable objects.
    report = {
        "status": "computed" if value is not None else "insufficient",
        "method": "seedtools-dd1",
        "region": policy.region,
        "run": job_id,
        "input_version": event["version"],
        "result_version": event["version"] + 1,
        "configuration_revision": data.get("configuration_revision"),
        "skill_revision": SKILL_REVISION,
        "skill_script_sha256": SCRIPT_SHA256,
        "compatibility_adapter": ADAPTER,
        "integration_water_level_db": 600.0,
        "magnitude": value,
        "stations": len(accepted),
        "aggregation": "median after configured station-deviation QC",
        "spread": max(r["ml"] for r in accepted) - min(r["ml"] for r in accepted)
        if accepted
        else None,
        "station_results": accepted,
        "excluded": failures + rejected,
        "evidence": [p["evidence"] for p in prepared],
        "parameters": policy.model_dump(),
        "message": "候选 ML：需复核区域曲线、台站响应和饱和效应"
        if value is not None
        else "有效台站不足，原震级已保留",
        "automatic": data.get("automatic", False),
    }
    (work / "magnitude.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    )
    report["diagnostics_ref"] = put_file(work / "magnitude.json")
    report["artifacts"] = {
        p.relative_to(work).as_posix(): put_file(p)
        for p in work.rglob("*")
        if p.is_file() and p.name not in {"engine.log", "commands.jsonl"}
    }
    with connect() as db:
        fence(db)
        current = dict(
            db.execute("SELECT * FROM events WHERE id=?", (event["id"],)).fetchone()
        )
        if current["version"] != event["version"]:
            return {
                "event": event["id"],
                "status": "stale",
                "message": "计算期间事件或震相已修改，结果未覆盖目录",
                "diagnostics_ref": report["diagnostics_ref"],
            }
        provenance = json.loads(current["provenance"] or "{}")
        provenance["magnitude"] = report
        changed = db.execute(
            "UPDATE events SET magnitude=?,magnitude_type=?,status=?,version=version+1,provenance=?,updated_at=? WHERE id=? AND version=?",
            (
                value if value is not None else current["magnitude"],
                "ML" if value is not None else current["magnitude_type"],
                "candidate" if value is not None else current["status"],
                json.dumps(provenance, ensure_ascii=False),
                now(),
                event["id"],
                event["version"],
            ),
        ).rowcount
        if changed != 1:
            raise ValueError("并发更新冲突，震级未覆盖目录")
        audit(
            db, "event", event["id"], current, report, "skill ML：" + report["message"]
        )
    return {
        "event": event["id"],
        "magnitude": value,
        "magnitude_type": "ML" if value is not None else None,
        "message": report["message"],
        "calculation": report,
    }
