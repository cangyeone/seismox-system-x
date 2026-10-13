"""Bounded reads of committed waveforms into a contiguous E/N/Z buffer at its declared sampling rate."""

import math
import numpy as np
from ..db import rows
from ..storage_refs import read_waveform


class WaitingForSamples(ValueError):
    """Normal asynchronous arrival, not a broken station or invalid model state."""


def text_time(sample, rate=100, origin=0):
    from datetime import datetime, timezone

    return (
        datetime.fromtimestamp(sample / rate + origin, timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def source_clock(station):
    from .picker import skill_module

    files = rows(
        "SELECT path FROM waveform_files WHERE station_id=? ORDER BY end DESC LIMIT 8",
        (station["id"],),
    )
    for item in files:
        try:
            stream = read_waveform(item["path"], headonly=True).select(
                network=station["network"],
                station=station["station"],
                location=station["location"],
                channel=station.get("channel") or "*",
            )
            components = skill_module().select_three_components(stream)
            if components:
                rates = {float(t.stats.sampling_rate) for _, t in components}
                if len(rates) != 1:
                    raise ValueError("原始三分量采样率不一致")
                rate = rates.pop()
                stamp = float(components[0][1].stats.starttime)
                return rate, stamp - round(stamp * rate) / rate
        except FileNotFoundError:
            continue
    raise WaitingForSamples("尚未收到完整原始三分量")


def read_samples(station, start, stop, rate=100, native=False, origin=0):
    from obspy import Stream, UTCDateTime
    from .picker import skill_module

    # Padding reduces FFT edge effects for non-100 Hz sources; no padding enters
    # the network. The accepted samples are kept unchanged in the station ring.
    guard = 2
    # Very low target rates may represent hours. Warm those windows in bounded
    # raw-time chunks instead of loading hours of high-rate source data at once.
    stop = min(stop, start + math.ceil(600 * rate))
    begin, finish = start / rate + origin - guard, stop / rate + origin + guard
    files = rows(
        "SELECT path FROM waveform_files WHERE station_id=? AND end>=? AND start<=? ORDER BY start LIMIT 128",
        (
            station["id"],
            text_time(start - guard * rate, rate, origin),
            text_time(stop + guard * rate, rate, origin),
        ),
    )
    if not files:
        # After retention or a long outage, advance only when the index proves
        # the next archived segment starts later. Read errors never skip data.
        later = rows(
            "SELECT start FROM waveform_files WHERE station_id=? AND start>? ORDER BY start LIMIT 1",
            (station["id"], text_time(stop + guard * rate, rate, origin)),
        )
        if later:
            first = math.ceil(
                (float(UTCDateTime(later[0]["start"])) - origin) * rate - 1e-3
            )
            width = stop - start
            return read_samples(station, first, first + width, rate, native, origin)
    from ..hot_waveforms import read_stream

    cached = read_stream(station, begin, finish)
    stream = cached if cached is not None else Stream()
    for item in ([] if cached is not None else files):
        try:
            stream += read_waveform(
                item["path"], starttime=UTCDateTime(begin), endtime=UTCDateTime(finish)
            )
        except FileNotFoundError:
            continue
    stream = stream.select(
        network=station["network"],
        station=station["station"],
        location=station["location"],
        channel=station.get("channel") or "*",
    )
    stream.merge(method=0, fill_value=None)
    components = skill_module().select_three_components(stream)
    if not components:
        raise WaitingForSamples("等待真实 E/N/Z 三分量采样")
    traces = [trace.copy() for _, trace in components]
    fs = float(traces[0].stats.sampling_rate)
    if fs <= 0 or any(abs(t.stats.sampling_rate - fs) > 1e-6 for t in traces):
        raise ValueError("三分量采样率不一致")
    if native and abs(fs - rate) > 1e-6:
        raise ValueError("原始采样率已变化，重建台站缓存")
    left = max(t.stats.starttime for t in traces)
    right = min(t.stats.endtime for t in traces)
    if right <= left:
        raise WaitingForSamples("三分量共同时间段不足")
    size = math.floor((right - left) * fs + 1e-4) + 1
    for trace in traces:
        offset = (left - trace.stats.starttime) * fs
        nearest = round(offset)
        if abs(offset - nearest) < 1e-3:
            # Integer sample slicing avoids ObsPy trim rounding a microsecond
            # discrepancy into a whole-sample shift at high sampling rates.
            trace.data = trace.data[nearest : nearest + size]
        else:
            if native:
                raise ValueError("三分量原始采样时钟未对齐；原始模式禁止插值")
            # Explicit resampling mode can align sub-sample clock offsets.
            # Both interpolation endpoints must be valid: never bridge a gap.
            source = np.asarray(trace.data, dtype=np.float64)
            bad = np.ma.getmaskarray(trace.data) | ~np.isfinite(source)
            positions = offset + np.arange(size)
            low = np.floor(positions).astype(int)
            high = np.minimum(low + 1, len(source) - 1)
            weight = positions - low
            values = source[low] * (1 - weight) + source[high] * weight
            trace.data = np.ma.array(values, mask=bad[low] | bad[high])
        trace.stats.starttime = left
    size = min(len(t) for t in traces)
    valid = np.ones(size, bool)
    for trace in traces:
        valid &= ~np.ma.getmaskarray(trace.data[:size])
        valid &= np.isfinite(np.asarray(trace.data[:size]))
    bounds = np.diff(np.r_[False, valid, False].astype(np.int8))
    for a, b in zip(np.flatnonzero(bounds == 1), np.flatnonzero(bounds == -1)):
        if b - a < 2:
            continue
        segment_start = traces[0].stats.starttime + int(a) / fs
        segment_end = traces[0].stats.starttime + int(b - 1) / fs
        padding = guard if not native and fs != rate else 0
        lo = max(
            start, math.ceil((float(segment_start) + padding - origin) * rate - 1e-3)
        )
        hi = min(
            stop, math.floor((float(segment_end) - padding - origin) * rate + 1e-3) + 1
        )
        if hi <= lo:
            continue
        output = []
        for trace in traces:
            part = trace.copy()
            part.data = np.asarray(trace.data[a:b], dtype=np.float64)
            part.stats.starttime = trace.stats.starttime + int(a) / fs
            if not native and fs != rate:
                # Same Fourier resampler as the pinned skill; never zero-fill a gap.
                part.resample(rate)
            offset = (lo / rate + origin - float(part.stats.starttime)) * rate
            if abs(offset - round(offset)) < 1e-3:
                values = part.data[int(round(offset)) : int(round(offset)) + hi - lo]
            else:
                if native:
                    raise ValueError("原始采样时间未对齐配置网格；拒绝隐式重采样")
                part.interpolate(
                    rate,
                    method="linear",
                    starttime=UTCDateTime(lo / rate + origin),
                    npts=hi - lo,
                )
                values = part.data
            output.append(values)
        count = min(map(len, output))
        if count:
            return lo, np.stack([v[:count] for v in output], axis=1).astype(np.float32)
    raise WaitingForSamples("等待连续三分量；缺口不补零、不固定重叠区震相")
