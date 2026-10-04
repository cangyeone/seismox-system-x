"""Associate only immutable streaming picks; no model invocation in this module."""

import json
from dataclasses import asdict
from ..config import settings
from ..db import connect, rows
from ..runtime_settings import task_config, accepts_pick
from ..message_bus import enabled as bus_enabled
from .stream_input import text_time


def decorate(records, station, path):
    from obspy import read, UTCDateTime
    from .picker import skill_module
    import numpy as np

    skill = skill_module()
    components = dict(skill.select_three_components(read(str(path), format="MSEED")))
    z = components["Z"]
    data = np.asarray(z.data, dtype=np.float64)
    prepared = skill.prepare_first_motion_trace(z)
    result = []
    for row in records:
        arrival = UTCDateTime(row["time"])
        sample = int(round((arrival - z.stats.starttime) * z.stats.sampling_rate))
        if not 0 <= sample < len(data):
            raise ValueError("固定震相超出证据波形范围")
        polarity, quality, score = "N", "", 0.0
        if row["phase"].startswith("P"):
            polarity, quality, score = skill.estimate_first_motion(
                z, arrival, min_score=0.6, prepared_trace=prepared
            )
        result.append(
            {
                "pick_id": row["id"],
                "event_id": "",
                "waveform_path": str(path),
                "trace_id": station["id"] + ".3C",
                "network": station["network"],
                "station": station["station"],
                "location": station["location"],
                "channel": "3C",
                "phase": row["phase"],
                "time": row["time"],
                "score": str(row["score"]),
                "snr": str(
                    skill.estimate_pick_snr(data, sample, z.stats.sampling_rate, 2, 2)
                ),
                "amplitude": str(
                    float(
                        np.max(
                            np.abs(
                                data[
                                    sample : min(
                                        len(data),
                                        sample + int(2 * z.stats.sampling_rate),
                                    )
                                ]
                            )
                        )
                    )
                ),
                "polarity": polarity,
                "polarity_quality": quality,
                "polarity_score": str(score),
                "picker": row["run"],
            }
        )
    return result


def submit(active, configuration, leases=None):
    from .association_plan import plan, advance, failed
    from .realtime import cached_window
    from ..storage_refs import pack_picks
    from ..jobs import enqueue_in_transaction
    from ..events import emit
    from ..liveness import beat

    entries = {
        e["station"]["id"]: e for e in active if e["buffer"].watermark is not None
    }
    parameters = task_config({"_configuration": configuration})
    claims = leases.snapshot() if leases else None
    if claims is not None and 0 not in claims:
        return 0, []
    queued, errors = 0, []
    blocked = set()
    for item in plan(entries, configuration):
        if item["group_id"] in blocked:
            continue
        beat("edge-association", ttl=180, phase="bundling")
        if leases:
            leases.touch()
        ids, start, end = item["ids"], item["start"], item["end"]
        job_id = item["job_id"]
        work = settings.data_dir / "edge-runs" / ("stream-" + job_id)
        waves = work / "waveforms"
        try:
            selected = rows(
                "SELECT * FROM realtime_picks WHERE station_id IN ("
                + ",".join("?" for _ in ids)
                + ") AND time>=? AND time<=? ORDER BY time,id",
                (*ids, text_time(start, 1), text_time(end, 1)),
            )
            selected = [p for p in selected if accepts_pick(p, parameters)]
            payload = None
            if len(selected) >= configuration["config"]["association"]["min_total"]:
                waves.mkdir(parents=True, exist_ok=True)
                picks = []
                for sid in sorted({p["station_id"] for p in selected}):
                    station = entries[sid]["station"]
                    path = cached_window(
                        station, text_time(start, 1), text_time(end, 1), waves
                    )
                    picks.extend(
                        decorate(
                            [p for p in selected if p["station_id"] == sid],
                            station,
                            path,
                        )
                    )
                payload = {
                    "start": text_time(start, 1),
                    "end": text_time(end, 1),
                    "station_ids": ids,
                    **parameters,
                    "_precomputed_picks": "object-bundle-v1",
                    "_input_bundle": pack_picks(picks, set(ids)),
                    "_association_slice": {
                        "schema": 1,
                        "group_id": item["group_id"],
                        "step_seconds": item["step"],
                        "window_seconds": end - start,
                    },
                    "_streaming": {
                        sid: {
                            **asdict(entries[sid]["buffer"].spec),
                            "use_diff": configuration["config"]["picking"]["use_diff"],
                            "sampling_mode": configuration["config"]["picking"][
                                "sampling_mode"
                            ],
                        }
                        for sid in ids
                    },
                }
            if payload:
                (work / "manifest.json").write_text(
                    json.dumps(
                        {
                            "configuration_revision": configuration["revision"],
                            "fixed_pick_ids": [p["id"] for p in selected],
                            "association_end": text_time(end, 1),
                            "group_id": item["group_id"],
                        }
                    )
                )
            with connect() as con:
                # Schedule and cursor move together; takeover never skips an unqueued slice.
                advance(con, item, claims)
                if payload:
                    if bus_enabled():
                        emit(
                            con,
                            "seismicx.picks.completed",
                            {
                                "run": "stream-" + job_id,
                                "jobs": [{"id": job_id, "payload": payload}],
                            },
                            event_id="stream:" + job_id,
                        )
                    else:
                        enqueue_in_transaction(con, "detect", payload, job_id)
            if payload:
                queued += 1

        except Exception as exc:
            from ..job_leases import LeaseLost

            if isinstance(exc, LeaseLost):
                raise
            blocked.add(item["group_id"])
            failed(item, type(exc).__name__, claims)
            errors.append(
                {
                    "station": ",".join(ids[:3]),
                    "error": "关联输入：" + type(exc).__name__,
                }
            )
    return queued, errors


def load_active(configuration):
    from datetime import datetime, timezone, timedelta
    from types import SimpleNamespace
    from .sliding import WindowSpec
    from .checkpoints import migrate
    from ..algorithm_contract import MODEL_SHA256

    migrate()
    cfg = configuration["config"]["picking"]
    cutoff = (
        (
            datetime.now(timezone.utc)
            - timedelta(seconds=settings.edge_max_input_lag_seconds)
        )
        .isoformat()
        .replace("+00:00", "Z")
    )
    # One metadata join, not 18,000 checkpoint queries or probability deserializations.
    stations = rows(
        "SELECT s.*,c.contract,c.watermark FROM stations s JOIN stream_checkpoints c ON c.station_id=s.id WHERE s.enabled=1 AND s.last_sample>=? AND c.watermark IS NOT NULL ORDER BY s.id",
        (cutoff,),
    )
    active = []
    for station in stations:
        contract = json.loads(station.pop("contract"))
        watermark = station.pop("watermark")
        if any(
            contract.get(k) != value
            for k, value in {
                "window": cfg["window_samples"],
                "step": cfg["step_samples"],
                "min_gap": cfg["min_gap_samples"],
                "diff": cfg["use_diff"],
                "sampling_mode": cfg["sampling_mode"],
                "model": MODEL_SHA256,
                "version": 2,
            }.items()
        ):
            continue
        if (
            cfg["sampling_mode"] == "resample"
            and contract["sample_rate"] != cfg["sample_rate_hz"]
        ):
            continue
        spec = WindowSpec(
            **{
                k: contract[k]
                for k in (
                    "window",
                    "step",
                    "min_gap",
                    "threshold",
                    "sample_rate",
                    "time_offset",
                )
            }
        )
        active.append(
            {
                "station": station,
                "buffer": SimpleNamespace(
                    spec=spec,
                    watermark=round((watermark - spec.time_offset) * spec.sample_rate),
                ),
            }
        )
    return active


def main():
    import time
    from ..db import init_db, state, now
    from ..runtime_settings import refresh
    from ..liveness import beat
    from ..service_runtime import service_lock
    from .leases import PartitionLeases

    init_db()
    with service_lock("edge-association"):
        leases = None
        while True:
            started = time.monotonic()
            beat("edge-association", ttl=180, phase="preparing")
            try:
                config = refresh()
                jobs, errors = 0, []
                if settings.edge_enabled and settings.inference_backend != "bm1684x":
                    if leases is not None and leases.error == "processing-stalled":
                        leases.close()
                        leases = None
                    if leases is None:
                        candidate = PartitionLeases("association")
                        leases = candidate.start()
                    leases.touch()
                    if 0 in leases.snapshot():
                        jobs, errors = submit(load_active(config), config, leases)
                report = {
                    "heartbeat": now(),
                    "jobs": jobs,
                    "errors": errors[:12],
                    "seconds": time.monotonic() - started,
                    "leader": bool(leases and 0 in leases.snapshot()),
                }
                if leases:
                    leases.touch(report)
                state(
                    "edge-association:" + settings.node_id
                    if settings.stream_cluster_enabled
                    else "edge-association",
                    report,
                )
            except Exception as exc:
                state(
                    "edge-association:" + settings.node_id
                    if settings.stream_cluster_enabled
                    else "edge-association",
                    {"heartbeat": now(), "error": type(exc).__name__},
                )
            beat("edge-association", ttl=30, phase="idle")
            time.sleep(
                max(
                    1,
                    min(5, settings.edge_interval_seconds)
                    - (time.monotonic() - started),
                )
            )


if __name__ == "__main__":
    main()
