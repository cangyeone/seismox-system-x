"""Station-local rings, cross-station batch inference and transactional checkpoints."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from dataclasses import asdict
import hashlib
import json
import math
import time
import numpy as np
from ..config import settings
from ..db import connect, rows, state, now
from . import checkpoints
from .leases import partition, fence
from ..algorithm_contract import MODEL_SHA256
from .sliding import SlidingStation, WindowSpec, PHASES
from .stream_input import read_samples, source_clock, text_time, WaitingForSamples


class StreamingWorker:
    def __init__(self, leases=None):
        self.leases = leases
        self.rotation = 0
        self.stations = {}
        self.engine = None
        self.engine_key = None
        self.configuration_key = None
        self.last_cleanup = 0.0
        self.clock = time.time

    def station(self, station, config):
        sid = station["id"]
        if sid in self.stations:
            return self.stations[sid]
        native = config["sampling_mode"] == "native"
        rate, origin = (
            source_clock(station) if native else (config["sample_rate_hz"], 0)
        )
        spec = WindowSpec(
            config["window_samples"],
            config["step_samples"],
            config["min_gap_samples"],
            sample_rate=rate,
            time_offset=round(origin, 6),
        )
        contract = {
            **asdict(spec),
            "diff": config["use_diff"],
            "sampling_mode": config["sampling_mode"],
            "model": MODEL_SHA256,
            "version": 2,
        }
        saved = checkpoints.read(sid)
        checkpoint = (
            saved.get("checkpoint")
            if saved and saved.get("contract") == contract
            else None
        )
        entry = {
            "buffer": SlidingStation(spec, checkpoint),
            "contract": contract,
            "station": station,
        }
        self.stations[sid] = entry
        return entry

    def load(self, station, config, stamp):
        entry = self.station(station, config)
        entry["station"] = station
        buffer = entry["buffer"]
        spec = buffer.spec
        latest = datetime.fromisoformat(
            station["last_sample"].replace("Z", "+00:00")
        ).timestamp()
        stop = min(
            math.floor((stamp - spec.time_offset) * spec.sample_rate),
            math.floor((latest - spec.time_offset) * spec.sample_rate) + 1,
        )
        available_stop = stop
        entry["available_stop"] = available_stop
        begin = buffer.end
        if begin is None:
            begin = stop // spec.step * spec.step - spec.window
        # Raw archival bytes remain the backlog; memory only holds a bounded slice.
        start = buffer.next_start if buffer.next_start is not None else begin
        stop = min(
            stop,
            start + spec.window + spec.step * (config["max_windows_per_station"] - 1),
        )
        needed = max(1, spec.window - len(buffer.buffer))
        if stop - begin >= needed:
            actual, data = read_samples(
                station,
                begin,
                stop,
                spec.sample_rate,
                native=config["sampling_mode"] == "native",
                origin=spec.time_offset,
            )
            buffer.append(actual, data[: max(0, available_stop - actual)])
        return entry

    def commit(self, entries, confirmed):
        count = 0
        with connect(timeout=10) as con:
            if self.leases:
                fence(con, "picking", {e["partition"]: e["lease"] for e in entries})
            for entry, picks in zip(entries, confirmed):
                station, buffer = entry["station"], entry["buffer"]
                spec, sid = buffer.spec, station["id"]
                run = (
                    f"stream-v3-{'diff' if entry['contract']['diff'] else 'raw'}:"
                    f"{spec.sample_rate:g}Hz:L{spec.window}:H{spec.step}:"
                    f"{entry['contract']['sampling_mode']}"
                )
                for phase, sample, score in picks:
                    stamp = text_time(sample, spec.sample_rate, spec.time_offset)
                    # Also protects upgrades/config changes from re-emitting an
                    # already fixed physical arrival. Never replace fixed picks.
                    existing = con.execute(
                        "SELECT id FROM realtime_picks WHERE station_id=? AND phase=? AND ABS(sx_epoch(time)-sx_epoch(?))<=? LIMIT 1",
                        (sid, PHASES[phase], stamp, spec.min_gap / spec.sample_rate),
                    ).fetchone()
                    if existing:
                        continue
                    key = hashlib.sha256(
                        (sid + PHASES[phase] + stamp).encode()
                    ).hexdigest()[:24]
                    con.execute(
                        "INSERT INTO realtime_picks VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                        (key, sid, PHASES[phase], stamp, score, run, now()),
                    )
                    count += 1
                watermark = buffer.watermark
                checkpoints.save(
                    con,
                    sid,
                    entry["contract"],
                    buffer.checkpoint(),
                    None
                    if watermark is None
                    else watermark / spec.sample_rate + spec.time_offset,
                )
        return count

    def tick(self, configuration):
        checkpoints.migrate()
        if self.leases:
            self.leases.touch()
        config = configuration["config"]["picking"]
        key = json.dumps(config, sort_keys=True)
        if self.configuration_key != key:
            self.stations.clear()  # rebuild from durable raw data / compatible checkpoints
            self.configuration_key = key
        started, stamp = time.perf_counter(), self.clock()
        clock = datetime.fromtimestamp(stamp, timezone.utc)
        cutoff = (
            (clock - timedelta(seconds=settings.edge_max_input_lag_seconds))
            .isoformat()
            .replace("+00:00", "Z")
        )
        subscriptions = rows("SELECT id,last_sample FROM stations WHERE enabled=1")
        stations = rows(
            "SELECT * FROM stations WHERE enabled=1 AND last_sample>=? ORDER BY id",
            (cutoff,),
        )
        online_total = len(stations)
        claims = self.leases.snapshot() if self.leases else None
        if claims is not None:
            stations = [
                s for s in stations if partition(s["id"], self.leases.count) in claims
            ]
        assigned = len(stations)
        capacity = settings.stream_station_capacity or settings.edge_max_stations
        # Fair bounded rotations instead of permanently ignoring IDs after LIMIT.
        if assigned > capacity:
            offset = self.rotation % assigned
            stations = (stations[offset:] + stations[:offset])[:capacity]
            self.rotation = (offset + len(stations)) % assigned
        current = {s["id"] for s in stations}
        self.stations = {
            sid: entry
            for sid, entry in self.stations.items()
            if sid in current
            and (
                claims is None
                or entry.get("lease") == claims.get(partition(sid, self.leases.count))
            )
        }
        lags = sorted(
            stamp
            - datetime.fromisoformat(
                s["last_sample"].replace("Z", "+00:00")
            ).timestamp()
            for s in subscriptions
            if s["last_sample"]
        )
        errors, ready, waiting = [], [], []
        from .picker import skill_module

        skill_module()

        def load_station(station):
            try:
                entry = self.load(station, config, stamp)
                if claims is not None:
                    p = partition(station["id"], self.leases.count)
                    entry.update(partition=p, lease=claims[p])
                return entry, None, None
            except WaitingForSamples as exc:
                # E/N/Z packets arrive independently. Keep overlap probabilities
                # and accepted raw history while the missing component catches up.
                return (
                    self.stations.get(station["id"]),
                    None,
                    {"station": station["id"], "reason": str(exc)},
                )
            except Exception as exc:
                # Rate changes, malformed input, and unavailable buffers cannot
                # poison another station; discard only this volatile cache.
                self.stations.pop(station["id"], None)
                return None, {"station": station["id"], "error": str(exc)[:200]}, None

        with ThreadPoolExecutor(max_workers=4) as pool:
            for entry, error, pending_input in pool.map(load_station, stations):
                if pending_input:
                    waiting.append(pending_input)
                if error:
                    errors.append(error)
                elif entry and entry["buffer"].ready:
                    ready.append(entry)
        engine_key = (
            config["window_samples"],
            config["batch_size"],
            config["use_diff"],
            settings.inference_backend,
        )
        if ready and self.engine_key != engine_key:
            from .batch_model import BatchEngine

            self.engine = BatchEngine(
                length=config["window_samples"],
                batch=config["batch_size"],
                use_diff=config["use_diff"],
                device="mps" if settings.inference_backend == "mps" else "cpu",
            )
            self.engine_key = engine_key
        calls_before = self.engine.calls if self.engine else 0
        seconds_before = self.engine.seconds if self.engine else 0
        fixed, windows, processed = 0, 0, set()
        for _ in range(config["max_windows_per_station"]):
            pending = [
                e
                for e in ready
                if e["station"]["id"] in self.stations and e["buffer"].ready
            ]
            if not pending:
                break
            for offset in range(0, len(pending), config["batch_size"]):
                batch = pending[offset : offset + config["batch_size"]]
                try:
                    output = self.engine.infer(
                        np.stack([e["buffer"].model_input() for e in batch])
                    )
                    confirmed = [
                        e["buffer"].accept(values) for e, values in zip(batch, output)
                    ]
                    fixed += self.commit(batch, confirmed)
                    if self.leases:
                        self.leases.touch()
                    windows += len(batch)
                    processed.update(e["station"]["id"] for e in batch)
                except Exception as exc:
                    for entry in batch:
                        sid = entry["station"]["id"]
                        self.stations.pop(sid, None)
                        errors.append({"station": sid, "error": str(exc)[:200]})
        active = [e for e in self.stations.values() if e["buffer"].windows]
        self.active = active
        rates = sorted({e["buffer"].spec.sample_rate for e in active})
        backlog = sum(
            max(
                0,
                1
                + (
                    e["available_stop"]
                    - e["buffer"].next_start
                    - e["buffer"].spec.window
                )
                // e["buffer"].spec.step,
            )
            for e in active
        )
        report = {
            "heartbeat": now(),
            "mode": "sample-driven-batch-v3",
            "subscribed": len(subscriptions),
            "processed_stations": len(processed),
            "active_stations": len(active),
            "online_seen": online_total,
            "assigned_stations": assigned,
            "owned_partitions": len(claims) if claims is not None else None,
            "over_capacity": max(0, assigned - capacity),
            "stale_stations": len(subscriptions)
            - sum(
                1
                for s in subscriptions
                if s["last_sample"] and s["last_sample"] >= cutoff
            ),
            "max_input_lag_seconds": settings.edge_max_input_lag_seconds,
            "input_lag_median_seconds": round(float(np.median(lags)), 1)
            if lags
            else None,
            "input_lag_p95_seconds": round(
                lags[min(len(lags) - 1, int(len(lags) * 0.95))], 1
            )
            if lags
            else None,
            "windows": windows,
            "backlog_windows": backlog,
            "picks": fixed,
            "pending_picks": sum(e["buffer"].provisional_count for e in active),
            "buffer_bytes": sum(
                e["buffer"].buffer.nbytes for e in self.stations.values()
            ),
            "discarded_on_gap": sum(e["buffer"].discarded_on_gap for e in active),
            "warmup_stations": len(self.stations) - len(active),
            "waiting_stations": len(waiting),
            "waiting": waiting[:12],
            "sample_rates_hz": rates,
            "sampling_mode": config["sampling_mode"],
            "window_samples": config["window_samples"],
            "step_samples": config["step_samples"],
            "overlap_samples": config["window_samples"] - config["step_samples"],
            "batch_size": config["batch_size"],
            "use_diff": config["use_diff"],
            "interval_seconds": config["poll_seconds"],
            "configuration_revision": configuration["revision"],
            "error_stations": len(errors),
            "errors": errors[:12],
            "association_jobs": 0,
            "cycle_seconds": time.perf_counter() - started,
            "station_progress": [
                {
                    "station": e["station"]["id"],
                    "sample_rate_hz": e["buffer"].spec.sample_rate,
                    "step_seconds": e["buffer"].spec.step
                    / e["buffer"].spec.sample_rate,
                    "fixed_before": text_time(
                        e["buffer"].watermark,
                        e["buffer"].spec.sample_rate,
                        e["buffer"].spec.time_offset,
                    ),
                }
                for e in active[:32]
            ],
        }
        report["lagging"] = backlog > 0
        if self.engine:
            state(
                "npu:" + settings.node_id if settings.stream_cluster_enabled else "npu",
                {
                    "heartbeat": now(),
                    "batch_size": self.engine.batch,
                    "batches": self.engine.calls - calls_before,
                    "inference_seconds": self.engine.seconds - seconds_before,
                    "backend": self.engine.backend,
                    "stations": len(processed),
                    "station_windows": windows,
                    "sequence": self.engine.sequence,
                    "use_diff": self.engine.use_diff,
                    "model_sha256": MODEL_SHA256,
                },
            )
        if self.leases:
            self.leases.touch(report)
        return report
