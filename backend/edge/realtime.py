"""Continuous shared NPU picking, then regional skill association/location jobs."""

import hashlib
import json
import shutil
import time
from datetime import datetime, timezone, timedelta
from ..config import settings
from ..message_bus import enabled as message_bus_enabled
from ..db import init_db, connect, rows, state, now
from ..algorithms import run_skill, read_csv
from ..jobs import enqueue
from ..liveness import beat


def cached_window(station, start, end, destination):
    from obspy import Stream, UTCDateTime

    files = rows(
        "SELECT path FROM waveform_files WHERE station_id=? AND end>=? AND start<=? ORDER BY start LIMIT 4096",
        (station["id"], start, end),
    )
    stream = Stream()
    for item in files:
        from ..storage_refs import read_waveform

        try:
            stream += read_waveform(
                item["path"],
                starttime=UTCDateTime(start),
                endtime=UTCDateTime(end),
            )
        except FileNotFoundError:
            continue
    if not stream:
        raise ValueError("尚未收到所选时间窗采样")
    stream.merge(method=1, fill_value=None)
    stream.trim(UTCDateTime(start), UTCDateTime(end))
    # Reject incomplete/gapped triplets; zero-filled holes are not live evidence.
    from .picker import skill_module

    skill = skill_module()
    components = skill.select_three_components(stream)
    if not components:
        raise ValueError("实时三分量尚不完整")
    import numpy as np

    common_start = max(t.stats.starttime for _, t in components)
    common_end = min(t.stats.endtime for _, t in components)
    if common_end - common_start < min(100, settings.edge_window_seconds * 0.6):
        raise ValueError("共同连续波形不足100秒")
    stream = Stream([t.copy().trim(common_start, common_end) for _, t in components])
    if any(
        np.ma.isMaskedArray(t.data) and np.ma.getmaskarray(t.data).any() for t in stream
    ):
        raise ValueError("时间窗存在数据缺口，等待连续采样")
    path = destination / (station["id"] + ".mseed")
    stream.write(str(path), format="MSEED")
    return path


def regional_groups(stations):
    # Overlap grids so boundary stations can participate in neighboring groups.
    groups = {}
    for shift in (0, 2.5):
        for s in stations:
            key = (
                shift,
                int((s["latitude"] + 90 + shift) // 5),
                int((s["longitude"] + 180 + shift) // 5),
            )
            groups.setdefault(key, []).append(s["id"])
    chunks = set()
    for ids in {tuple(sorted(g)) for g in groups.values()}:
        if len(ids) < 3:
            continue
        for start in range(0, len(ids), 24):
            chunk = ids[start : start + 32]
            # Eight shared stations between adjacent dense chunks provide common
            # arrival evidence for catalog deduplication. Keep the final tail.
            chunks.add(chunk if len(chunk) >= 3 else ids[-3:])
    return [list(ids) for ids in sorted(chunks)]


def cleanup_completed_edge_inputs(cutoff):
    """Expire automatic no-event input copies; preserve event and manual evidence."""
    jobs = rows(
        "SELECT id,result FROM jobs WHERE status='completed' AND kind='detect' "
        "AND payload LIKE '%_precomputed_picks%' AND sx_epoch(updated_at)<sx_epoch(?)",
        (datetime.fromtimestamp(cutoff, timezone.utc).isoformat(),),
    )
    for job in jobs:
        result = json.loads(job["result"] or "{}")
        if "events" not in result or result["events"]:
            continue
        work = settings.data_dir / "runs" / job["id"]
        waves = work / "waveforms"
        if not waves.is_dir():
            continue
        for path in waves.glob("*.mseed"):
            if rows("SELECT id FROM picks WHERE waveform_path=? LIMIT 1", (str(path),)):
                continue
            with connect() as db:
                db.execute("DELETE FROM waveform_files WHERE path=?", (str(path),))
            path.unlink(missing_ok=True)
        if not list(waves.iterdir()):
            waves.rmdir()
            (work / "inputs-expired.json").write_text(
                json.dumps(
                    {
                        "expired_at": now(),
                        "reason": "automatic window produced no catalog event",
                    }
                )
            )


def cleanup():
    from ..service_runtime import retention_lock

    with retention_lock() as allowed:
        if allowed:
            _cleanup()


def _cleanup():
    cutoff = time.time() - settings.edge_run_retention_hours * 3600
    cleanup_completed_edge_inputs(cutoff)
    for path in (settings.data_dir / "edge-runs").glob("*"):
        if path.is_dir() and path.stat().st_mtime < cutoff:
            pending = rows(
                "SELECT payload FROM jobs WHERE status IN ('queued','running') AND payload LIKE ?",
                ("%" + str(path) + "%",),
            )
            bus_pending = (
                rows(
                    "SELECT id FROM outbox WHERE subject='seismicx.picks.completed' AND payload LIKE ? AND NOT EXISTS (SELECT 1 FROM inbox WHERE consumer='association' AND message_id=outbox.id)",
                    ("%" + str(path) + "%",),
                )
                if message_bus_enabled()
                else []
            )
            if not pending and not bus_pending:
                shutil.rmtree(path)
    with connect() as db:
        db.execute(
            "DELETE FROM realtime_picks WHERE sx_epoch(time)<sx_epoch(?)",
            ((datetime.now(timezone.utc) - timedelta(days=7)).isoformat(),),
        )


def legacy_cycle():
    from ..runtime_settings import refresh, task_config, accepts_pick

    configuration = refresh()
    parameters = task_config({"_configuration": configuration})
    started = time.perf_counter()
    end = datetime.now(timezone.utc) - timedelta(
        seconds=settings.edge_input_delay_seconds
    )
    start = end - timedelta(seconds=settings.edge_window_seconds)
    start_text = start.isoformat().replace("+00:00", "Z")
    end_text = end.isoformat().replace("+00:00", "Z")
    clock = datetime.now(timezone.utc)
    cutoff = (
        (clock - timedelta(seconds=settings.edge_max_input_lag_seconds))
        .isoformat()
        .replace("+00:00", "Z")
    )
    subscriptions = rows("SELECT id,last_sample FROM stations WHERE enabled=1")
    lags = sorted(
        (
            clock - datetime.fromisoformat(s["last_sample"].replace("Z", "+00:00"))
        ).total_seconds()
        for s in subscriptions
        if s["last_sample"]
    )
    stations = rows(
        "SELECT * FROM stations WHERE enabled=1 AND last_sample>=? ORDER BY id LIMIT ?",
        (cutoff, settings.edge_max_stations),
    )
    run = "edge-" + end.strftime("%Y%m%dT%H%M%S")
    work = settings.data_dir / "edge-runs" / run
    waves = work / "waveforms"
    waves.mkdir(parents=True, exist_ok=True)
    ready = []
    errors = []
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from .picker import skill_module

    skill_module()  # initialize the shared module before concurrent reads
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = {
            pool.submit(cached_window, station, start_text, end_text, waves): station
            for station in stations
        }
        for future in as_completed(pending):
            station = pending[future]
            try:
                future.result()
                ready.append(station)
            except Exception as exc:
                errors.append({"station": station["id"], "error": str(exc)[:160]})
    ready.sort(key=lambda s: s["id"])
    previous = state("edge") or {}
    status = {
        "heartbeat": now(),
        "run": run,
        "subscribed": len(subscriptions),
        "input_lag_median_seconds": round(__import__("statistics").median(lags), 1)
        if lags
        else None,
        "input_lag_p95_seconds": round(
            lags[min(len(lags) - 1, int(len(lags) * 0.95))], 1
        )
        if lags
        else None,
        "stale_stations": len(subscriptions) - len(stations),
        "max_input_lag_seconds": settings.edge_max_input_lag_seconds,
        "online_seen": len(stations),
        "processed_stations": len(ready),
        "window_start": start_text,
        "window_end": end_text,
        "interval_seconds": settings.edge_interval_seconds,
        "errors": errors[:12],
        "cycles": previous.get("cycles", 0) + 1,
    }
    if ready:
        run_skill(
            [
                "pick",
                "-w",
                waves,
                "-o",
                work / "picks.csv",
                "--errors",
                work / "pick-errors.csv",
                "--phases",
                "Pg,Sg,Pn,Sn",
            ],
            work,
        )
        picks = read_csv(work / "picks.csv")
        from ..storage_refs import pack_picks

        requests = []
        for ids in regional_groups(ready):
            if (
                len(
                    [
                        p
                        for p in picks
                        if f"{p['network']}.{p['station']}.{p['location']}" in ids
                        and accepts_pick(p, parameters)
                    ]
                )
                < configuration["config"]["association"]["min_total"]
            ):
                continue
            requests.append(
                dict(
                    payload={
                        "start": start_text,
                        "end": end_text,
                        "station_ids": ids,
                        **parameters,
                        "_precomputed_picks": "object-bundle-v1",
                        "_input_bundle": pack_picks(picks, set(ids)),
                    },
                    id=hashlib.sha256((run + "|" + ",".join(ids)).encode()).hexdigest()[
                        :32
                    ],
                )
            )
        with connect() as db:
            for p in picks:
                sid = f"{p['network']}.{p['station']}.{p['location']}"
                # Across windows, small numerical shifts must not multiply one arrival.
                duplicate = db.execute(
                    "SELECT 1 FROM realtime_picks WHERE station_id=? AND phase=? AND ABS(sx_epoch(time)-sx_epoch(?))<1 LIMIT 1",
                    (sid, p["phase"], p["time"]),
                ).fetchone()
                if not duplicate:
                    key = hashlib.sha256(
                        (sid + p["phase"] + p["time"]).encode()
                    ).hexdigest()[:24]
                    db.execute(
                        "INSERT INTO realtime_picks VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                        (
                            key,
                            sid,
                            p["phase"],
                            p["time"],
                            float(p["score"]),
                            run,
                            now(),
                        ),
                    )
            if message_bus_enabled():
                from ..events import emit

                for request in requests or [None]:
                    emit(
                        db,
                        "seismicx.picks.completed",
                        {"run": run, "jobs": [request] if request else []},
                        event_id=run + ":" + (request["id"] if request else "empty"),
                    )

        jobs = (
            requests
            if message_bus_enabled()
            else [enqueue("detect", request["payload"]) for request in requests]
        )
        status.update(picks=len(picks), association_jobs=len(jobs), npu=state("npu"))
    else:
        status.update(picks=0, association_jobs=0)
    status["configuration_revision"] = configuration["revision"]
    status["cycle_seconds"] = time.perf_counter() - started
    status["lagging"] = status["cycle_seconds"] > settings.edge_interval_seconds
    status["heartbeat"] = now()
    state("edge", status)
    (work / "manifest.json").write_text(
        json.dumps(status, ensure_ascii=False, indent=2)
    )
    cleanup()
    return status


_stream_worker = None


def cycle():
    global _stream_worker
    from ..runtime_settings import refresh

    if settings.inference_backend == "bm1684x":
        return legacy_cycle()
    from .stream_worker import StreamingWorker

    configuration = refresh()
    if (
        _stream_worker is not None
        and _stream_worker.leases.error == "processing-stalled"
    ):
        _stream_worker.leases.close()
        _stream_worker = None
    if _stream_worker is None:
        from .leases import PartitionLeases

        _stream_worker = StreamingWorker(PartitionLeases("picking").start())
    report = _stream_worker.tick(configuration)
    report["association_jobs"] = (
        state(
            "edge-association:" + settings.node_id
            if settings.stream_cluster_enabled
            else "edge-association"
        )
        or {}
    ).get("jobs", 0)
    state(
        "edge:" + settings.node_id if settings.stream_cluster_enabled else "edge",
        report,
    )
    if time.monotonic() - _stream_worker.last_cleanup >= 300:
        cleanup()
        _stream_worker.last_cleanup = time.monotonic()
    return report


def main():
    import fcntl

    init_db()
    lock = (settings.data_dir / "edge-worker.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if settings.inference_backend not in {"bm1684x", "mps", "torch-cpu", "cpu"}:
        raise RuntimeError("Continuous worker requires bm1684x, mps, or torch-cpu")
    if settings.stream_cluster_enabled and settings.inference_backend == "bm1684x":
        raise ValueError("多机拾取仅支持 v3 batch JIT 后端")
    while True:
        beat("edge", ttl=settings.edge_cycle_timeout_seconds, phase="processing")
        started = time.monotonic()
        try:
            if settings.edge_enabled:
                cycle()
        except Exception as exc:
            key = (
                "edge:" + settings.node_id
                if settings.stream_cluster_enabled
                else "edge"
            )
            previous = state(key) or {}
            state(key, {**previous, "heartbeat": now(), "error": str(exc)[:500]})
        interval = (
            settings.edge_interval_seconds
            if settings.inference_backend == "bm1684x"
            else settings.pick_poll_seconds
        )
        beat("edge", ttl=max(30, interval + 30), phase="idle")
        time.sleep(max(0.2, interval - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
