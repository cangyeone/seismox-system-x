"""Waveform presentation owns its queue and has no model or bulletin dependencies."""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from .db import rows, now
from .geography import distance
from .presentation_keys import fingerprint
from .presentation_store import cached, save
from .task_queue import DurableQueue


def wave_bundle(event):
    from .sources import waveforms_view
    from concurrent.futures import ThreadPoolExecutor, as_completed

    origin = datetime.fromisoformat(event["origin_time"].replace("Z", "+00:00"))
    start = (origin - timedelta(seconds=20)).isoformat().replace("+00:00", "Z")
    # Ten minutes includes many regional/teleseismic P arrivals. Far arrivals may fall outside.
    end_time = min(
        origin + timedelta(seconds=580),
        datetime.now(timezone.utc) - timedelta(seconds=25),
    )
    if end_time <= origin:
        return {
            "status": "pending",
            "waves": [],
            "errors": ["地震刚发生，等待震后波形到达"],
            "retry_at": time.time() + 60,
        }
    end = end_time.isoformat().replace("+00:00", "Z")
    stations = rows("SELECT * FROM stations")
    for station in stations:
        station["distance_km"] = distance(event, station)
    # Use geographically separated distance rows; do not pile up collocated channels.
    selected, seen = [], set()
    for station in sorted(stations, key=lambda s: s["distance_km"]):
        code = (station["network"], station["station"])
        if code not in seen:
            selected.append(station)
            seen.add(code)
        if len(selected) == 4:
            break
    waves, errors = [], []

    def fetch(station):
        wave = waveforms_view(station, start, end)
        wave["traces"] = [t for t in wave["traces"] if t["id"].endswith("Z")][:1]
        if not wave["traces"] or not any(
            p[1] is not None for p in wave["traces"][0]["points"]
        ):
            raise ValueError("该时段无可用垂直分量")
        return {**wave, "distance_km": station["distance_km"]}

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {pool.submit(fetch, s): s for s in selected}
        for future in as_completed(futures):
            station = futures[future]
            try:
                waves.append(future.result())
            except Exception:
                errors.append(station["id"] + "：公开源暂未提供该时段垂直分量")
    return {
        "status": "ready" if waves else "unavailable",
        "waves": sorted(waves, key=lambda w: w["distance_km"])[:3],
        "errors": errors,
        "start": start,
        "end": end,
        "origin_time": event["origin_time"],
        "fetched_at": now(),
        "retry_at": time.time()
        + (600 if not waves or (end_time - origin).total_seconds() < 580 else 86400),
        "note": "真实记录，按实际震中距与相对发震时间绘制；不表示已确认该事件震相。每道独立归一化，单位 counts。",
    }


class WaveService:
    def __init__(self):
        self.wave_queue = DurableQueue("waves", maxsize=6)

    def waves(self, event, prepare=False):
        key = "wave:" + fingerprint(event)
        result = cached(key)
        retry = not result or result.get("retry_at", 0) < time.time()
        if prepare and retry and not self.wave_queue.pending(key):
            try:
                self.wave_queue.put_nowait((key, dict(event)))
            except asyncio.QueueFull:
                return result or {
                    "status": "deferred",
                    "waves": [],
                    "errors": ["波形准备队列已满"],
                }
        return result or {
            "status": "queued" if self.wave_queue.pending(key) else "idle",
            "waves": [],
            "errors": [],
        }

    async def wave_worker(self):
        while True:
            key, event = await self.wave_queue.get()
            try:
                result = await asyncio.to_thread(wave_bundle, event)
                save(key, result)
            except asyncio.CancelledError:
                self.wave_queue.release()
                raise
            except Exception:
                save(
                    key,
                    {
                        "status": "unavailable",
                        "waves": [],
                        "errors": ["事件波形暂不可用"],
                        "retry_at": time.time() + 600,
                    },
                )
            finally:
                self.wave_queue.task_done()
