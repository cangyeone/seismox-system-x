"""Optional same-host MAP_SHARED rings containing only durably committed samples.

This cache is disposable. A miss, lock contention or corruption falls back to the
waveform archive. No cache operation can delay a collector waiting for another
process; readers copy under a nonblocking shared lock, writers use an exclusive
lock and an invalid header while changing the ring.
"""

import fnmatch
import hashlib
import json
import math
import mmap
import os
import time
import queue
import threading
from contextlib import contextmanager
import fcntl
import numpy as np
from .config import settings

HEADER = 4096
_pending = queue.Queue(maxsize=8)
_writer = None
_writer_lock = threading.Lock()


def root():
    return settings.data_dir / "hot-waveforms"


def directory(station_id):
    return root() / hashlib.sha256(station_id.encode()).hexdigest()


@contextmanager
def locked(handle, exclusive=False):
    fcntl.flock(handle, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    try:
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)


def header(mapping):
    raw = mapping[:HEADER].split(b"\0", 1)[0]
    return json.loads(raw) if raw else None


def write_header(mapping, value):
    raw = json.dumps(value, separators=(",", ":")).encode()
    if len(raw) >= HEADER:
        raise ValueError("Hot waveform header too large")
    mapping[:HEADER] = raw + b"\0" * (HEADER - len(raw))


def make_room(size):
    """Allocation is serialized; skip busy rings rather than blocking acquisition."""
    files = sorted(root().glob("*/*.ring"), key=lambda p: p.stat().st_mtime)
    total = sum(p.stat().st_size for p in files)
    limit = settings.hot_waveform_max_mb * 1024**2
    for path in files:
        if total + size <= limit:
            break
        try:
            with path.open("rb") as handle, locked(handle, True):
                total -= path.stat().st_size
                path.unlink()
                try:
                    path.parent.rmdir()
                except OSError:
                    pass
        except (OSError, ValueError):
            continue
    return total + size <= limit


def publish(trace):
    if not settings.hot_waveform_enabled:
        return False
    data = np.asarray(trace.data, dtype=np.float32)
    if np.ma.isMaskedArray(trace.data) or data.ndim != 1 or not np.isfinite(data).all():
        return False
    capacity = settings.hot_waveform_samples
    rate, start = float(trace.stats.sampling_rate), float(trace.stats.starttime)
    if not 0 < rate <= 1000 or not math.isfinite(start) or not len(data):
        return False
    sid = f"{trace.stats.network}.{trace.stats.station}.{trace.stats.location}"
    folder = directory(sid)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / (hashlib.sha256(trace.id.encode()).hexdigest() + ".ring")
    size = HEADER + capacity * 4
    # Global allocation lock is nonblocking too; streaming simply bypasses cache.
    with (
        (root() / "allocation.lock").open("a+b") as allocation,
        locked(allocation, True),
    ):
        if path.exists() and path.stat().st_size != size:
            with path.open("rb") as old_file, locked(old_file, True):
                path.unlink()
        if not path.exists():
            if not make_room(size):
                return False
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            try:
                os.ftruncate(fd, size)
            finally:
                os.close(fd)
        with path.open("r+b") as handle, locked(handle, True):
            if os.fstat(handle.fileno()).st_size != size:
                return False
            with mmap.mmap(handle.fileno(), size) as mapping:
                try:
                    old = header(mapping)
                except (ValueError, UnicodeDecodeError):
                    old = None
                meta = {
                    "schema": 1,
                    "id": trace.id,
                    "rate": rate,
                    "start": start,
                    "count": 0,
                    "head": 0,
                    "capacity": capacity,
                    "updated": time.time(),
                }
                if (
                    old
                    and old.get("schema") == 1
                    and old.get("id") == trace.id
                    and old.get("rate") == rate
                ):
                    expected = old["start"] + old["count"] / rate
                    if start < expected - 0.001 / rate:
                        # Historical/replayed packets never overwrite newer cached evidence.
                        return False
                    if abs(start - expected) * rate < 0.001:
                        meta = {**old, "updated": time.time()}
                write_header(mapping, None)  # A killed writer leaves a cache miss.
                ring = np.ndarray(
                    (capacity,), np.float32, buffer=mapping, offset=HEADER
                )
                if len(data) >= capacity:
                    ring[:] = data[-capacity:]
                    meta.update(
                        start=start + (len(data) - capacity) / rate,
                        count=capacity,
                        head=0,
                    )
                else:
                    count, head = meta["count"], meta["head"]
                    end = (head + count) % capacity
                    first = min(len(data), capacity - end)
                    ring[end : end + first] = data[:first]
                    ring[: len(data) - first] = data[first:]
                    overflow = max(0, count + len(data) - capacity)
                    meta.update(
                        start=meta["start"] + overflow / rate,
                        count=min(capacity, count + len(data)),
                        head=(head + overflow) % capacity,
                    )
                del ring
                write_header(mapping, meta)
            os.utime(path, None)
    return True


def publish_committed(traces):
    """Invoked after fsync and capture transaction commit; failures are cache misses."""
    if not settings.hot_waveform_enabled:
        return
    global _writer

    def consume():
        while True:
            batch = _pending.get()
            try:
                for trace in batch:
                    try:
                        publish(trace)
                    except Exception:
                        continue
            finally:
                _pending.task_done()

    with _writer_lock:
        if _writer is None or not _writer.is_alive():
            _writer = threading.Thread(
                target=consume, daemon=True, name="hot-waveform-cache"
            )
            _writer.start()
    try:
        _pending.put_nowait(tuple(traces))
    except queue.Full:
        pass  # Bounded, expendable cache; durable samples are already committed.


def read_stream(station, begin, finish):
    from obspy import Stream, Trace, UTCDateTime

    if not settings.hot_waveform_enabled:
        return None
    result = Stream()
    try:
        for path in directory(station["id"]).glob("*.ring"):
            with path.open("rb") as handle, locked(handle):
                size = os.fstat(handle.fileno()).st_size
                if size < HEADER:
                    continue
                with mmap.mmap(
                    handle.fileno(), size, access=mmap.ACCESS_READ
                ) as mapping:
                    meta = header(mapping)
                    if not meta or meta.get("schema") != 1:
                        continue
                    net, sta, loc, channel = meta["id"].split(".")
                    if (net, sta, loc) != (
                        station["network"],
                        station["station"],
                        station["location"],
                    ) or not fnmatch.fnmatchcase(
                        channel, station.get("channel") or "*"
                    ):
                        continue
                    rate = meta["rate"]
                    lo = math.floor((begin - meta["start"]) * rate + 1e-3)
                    hi = math.ceil((finish - meta["start"]) * rate - 1e-3) + 1
                    cap, count, head = meta["capacity"], meta["count"], meta["head"]
                    if not (
                        0 <= lo < hi <= count <= cap
                        and 0 <= head < cap
                        and size == HEADER + cap * 4
                    ):
                        continue
                    ring = np.ndarray((cap,), np.float32, buffer=mapping, offset=HEADER)
                    values = ring[(head + np.arange(lo, hi)) % cap].copy()
                    del ring
                    if not np.isfinite(values).all():
                        continue
                    result += Trace(
                        values,
                        header={
                            "network": net,
                            "station": sta,
                            "location": loc,
                            "channel": channel,
                            "sampling_rate": rate,
                            "starttime": UTCDateTime(meta["start"] + lo / rate),
                        },
                    )
        # Use only a complete E/N/Z (or 1/2/Z) set; incomplete cache is not partial input.
        endings = {t.stats.channel[-1] for t in result}
        return (
            result if {"Z", "N", "E"} <= endings or {"Z", "1", "2"} <= endings else None
        )
    except Exception:
        return None


def status():
    try:
        files = list(root().glob("*/*.ring"))
        return {
            "enabled": settings.hot_waveform_enabled,
            "backend": "mmap-shared-ring",
            "channels": len(files),
            "bytes": sum(p.stat().st_size for p in files),
            "limit_mb": settings.hot_waveform_max_mb,
            "samples_per_channel": settings.hot_waveform_samples,
        }
    except OSError:
        return {"enabled": settings.hot_waveform_enabled, "status": "unavailable"}
