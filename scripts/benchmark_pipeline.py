"""Disposable synthetic acquisition -> outbox -> local durable bus -> index benchmark.

Does not contact a seismic source, use the production database, or run a detector.
A one-shot replay is not evidence of sustained 18,000-station or NPU capacity.
"""

import argparse
import asyncio
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def benchmark(stations, ingest_stations, seconds):
    import numpy as np
    from obspy import Stream, Trace, UTCDateTime
    from backend.config import settings
    from backend import db, capture_store
    from backend.edge.archive import ArchiveBatch
    from backend.adapters.local_queue import LocalMessageBus
    from backend.bus import publish_round, process

    if not 1 <= ingest_stations <= stations <= 20000 or not 1 <= seconds <= 10:
        raise ValueError(
            "Bounded benchmark: at most 20k stations and 10 seconds per station"
        )
    previous = settings.model_dump()
    with tempfile.TemporaryDirectory(prefix="seismicx-capacity-") as folder:
        try:
            for key, value in dict(
                data_dir=Path(folder),
                database_url="",
                capture_spool=True,
                backfill_enabled=True,
                queue_backend="local",
                nats_url="",
                node_id="benchmark",
                object_backend="local",
                object_root=None,
            ).items():
                setattr(settings, key, value)
            started = time.perf_counter()
            db.init_db()
            capture_store.init_db()
            with db.connect() as con:
                con.executemany(
                    "INSERT INTO stations(id,network,station,latitude,longitude,enabled,updated_at) VALUES (?,?,?,?,?,1,?)",
                    [
                        (f"ZZ.{i:05d}.", "ZZ", f"{i:05d}", 30.0, 100.0, db.now())
                        for i in range(stations)
                    ],
                )
            capture_store.sync_stations()
            metadata_seconds = time.perf_counter() - started
            batch = ArchiveBatch("synthetic", max_packets=128)
            flushes = []
            origin = UTCDateTime()
            waveform = np.arange(seconds * 100, dtype=np.int32)
            started = time.perf_counter()
            for i in range(ingest_stations):
                sid = f"ZZ_{i:05d}"
                traces = Stream(
                    [
                        Trace(
                            waveform.copy(),
                            header={
                                "network": "ZZ",
                                "station": f"{i:05d}",
                                "location": "",
                                "channel": "BH" + channel,
                                "starttime": origin,
                                "sampling_rate": 100,
                            },
                        )
                        for channel in "ENZ"
                    ]
                )
                batch.add(
                    sid, i, traces, {sid: [{"id": f"ZZ.{i:05d}.", "location": ""}]}
                )
                if batch.count >= 128:
                    tick = time.perf_counter()
                    batch.flush()
                    flushes.append(time.perf_counter() - tick)
            tick = time.perf_counter()
            batch.flush()
            flushes.append(time.perf_counter() - tick)
            ingestion_seconds = time.perf_counter() - started
            files = list((Path(folder) / "waveforms").glob("*.mseed"))
            raw_size = sum(p.stat().st_size for p in files)

            async def relay():
                bus = LocalMessageBus(Path(folder) / "local-queue.sqlite3")
                sent, consumed = 0, 0
                while True:
                    count, errors = await publish_round(bus)
                    assert not errors, errors
                    sent += count
                    while message := await bus.receive(
                        "seismicx.waveform.ready", "benchmark-v1"
                    ):
                        process("waveforms", message.data)
                        await message.ack()
                        consumed += 1
                    if not count:
                        break
                await bus.close()
                return sent, consumed

            started = time.perf_counter()
            sent, consumed = asyncio.run(relay())
            relay_seconds = time.perf_counter() - started
            indexed = db.one("SELECT count(*) AS n FROM waveform_files")["n"]
            assert indexed == ingest_stations * 3
            assert not capture_store.rows("SELECT id FROM outbox LIMIT 1")
            return {
                "kind": "synthetic-one-shot-not-live-capacity",
                "station_metadata": stations,
                "ingested_stations": ingest_stations,
                "channels": ingest_stations * 3,
                "sample_rate_hz": 100,
                "samples_per_channel": seconds * 100,
                "metadata_seconds": round(metadata_seconds, 3),
                "ingestion_seconds": round(ingestion_seconds, 3),
                "flush_p50_seconds": round(statistics.median(flushes), 4),
                "flush_p95_seconds": round(
                    sorted(flushes)[min(len(flushes) - 1, int(len(flushes) * 0.95))], 4
                ),
                "written_bytes": raw_size,
                "relay_and_index_seconds": round(relay_seconds, 3),
                "messages_published": sent,
                "messages_committed": consumed,
                "indexed_files": indexed,
                "pending_after": 0,
                "detector_exercised": False,
                "external_network_exercised": False,
                "raw_18000_station_bytes_per_second_at_3x100hz_int32": 18000
                * 3
                * 100
                * 4,
            }
        finally:
            for key, value in previous.items():
                setattr(settings, key, value)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stations", type=int, default=18000)
    parser.add_argument("--ingest-stations", type=int, default=512)
    parser.add_argument("--seconds", type=int, default=5)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = benchmark(args.stations, args.ingest_stations, args.seconds)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
