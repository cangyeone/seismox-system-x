"""Bounded, per-station evidence preparation. Only the skill calibrates amplitudes."""

import hashlib
import io
import json
from pathlib import Path
from .db import state, now
from .storage_refs import read_bytes, read_waveform, put_bytes


def import_inventory(path):
    from obspy import read_inventory

    data = Path(path).read_bytes()
    if len(data) > 40_000_000:
        raise ValueError("StationXML 超过 40 MB")
    inventory = read_inventory(io.BytesIO(data))
    if not any(c.response for n in inventory for s in n for c in s):
        raise ValueError("StationXML 中没有通道仪器响应")
    record = {
        "ref": put_bytes(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "imported_at": now(),
    }
    state("magnitude:inventory", record)
    return record


def response_for(station, start, end, imported=None):
    from obspy import read_inventory
    from .sources import PROVIDERS, get

    if imported:
        return (
            read_inventory(io.BytesIO(read_bytes(imported["ref"]))),
            imported["ref"],
            "imported StationXML",
        )
    provider = PROVIDERS[station["provider"]]
    query = dict(
        net=station["network"],
        sta=station["station"],
        loc=station["location"] or "*",
        cha=station["channel"],
        start=str(start),
        end=str(end),
        level="response",
        format="xml",
    )
    key = (
        "magnitude:response:"
        + hashlib.sha256(
            json.dumps([provider, query], sort_keys=True).encode()
        ).hexdigest()
    )
    cached = state(key)
    if cached:
        try:
            return (
                read_inventory(io.BytesIO(read_bytes(cached["ref"]))),
                cached["ref"],
                provider,
            )
        except (OSError, ValueError):
            pass
    data = get(provider + "/fdsnws/station/1/query", query).content
    inventory = read_inventory(io.BytesIO(data))
    ref = put_bytes(data)
    state(key, {"ref": ref, "fetched_at": now()})
    return inventory, ref, provider


def choose_stream(stream, station, start, end, inventory, policy):
    """Reject gaps/padding, mixed locations, missing responses and obvious clipping."""
    import numpy as np
    from obspy import Stream

    groups = {}
    selected = stream.select(network=station["network"], station=station["station"])
    if station["location"]:
        selected = selected.select(location=station["location"])
    selected = selected.copy()
    selected.merge(
        method=0, fill_value=None
    )  # missing/conflicting samples remain masked
    for trace in selected:
        component = trace.stats.channel[-1:]
        if component not in ("E", "N", "1", "2"):
            continue
        if trace.stats.starttime > start or trace.stats.endtime < end:
            continue
        tr = trace.copy().trim(start, end, nearest_sample=False)
        x = np.asarray(tr.data)
        if (
            len(x) < 8
            or np.ma.is_masked(tr.data)
            or not np.isfinite(x).all()
            or np.ptp(x.astype(float)) == 0
        ):
            continue
        if trace.stats.sampling_rate / 2 <= policy.pre_filt_f4:
            continue
        if np.issubdtype(x.dtype, np.integer) and (
            np.any(x == np.iinfo(x.dtype).min) or np.any(x == np.iinfo(x.dtype).max)
        ):
            continue
        extrema = (x == x.max()) | (x == x.min())
        if np.any(
            extrema[:-2]
            & extrema[1:-1]
            & extrema[2:]
            & (x[:-2] == x[1:-1])
            & (x[1:-1] == x[2:])
        ):
            continue
        try:
            # Response epochs must cover the entire amplitude window.
            channels = inventory.select(
                network=tr.stats.network,
                station=tr.stats.station,
                location=tr.stats.location,
                channel=tr.stats.channel,
                time=start,
            )
            candidates = [
                c
                for n in channels
                for s in n
                for c in s
                if (c.end_date is None or c.end_date >= end)
            ]
            if len(candidates) != 1 or not candidates[0].response:
                continue
            sensitivity = candidates[0].response.instrument_sensitivity
            if (
                sensitivity is None
                or not np.isfinite(sensitivity.value)
                or sensitivity.value <= 0
                or sensitivity.input_units.upper().replace(" ", "")
                not in {"M", "M/S", "M/SEC", "M/S**2", "M/(S**2)", "M/S/S", "M/SEC**2"}
            ):
                continue
            channels.get_response(tr.id, start)
        except Exception:
            continue
        key = (tr.stats.location, tr.stats.channel[:-1])
        family = "E" if component in ("E", "1") else "N"
        groups.setdefault(key, {}).setdefault(family, trace)
    for key, components in sorted(
        groups.items(), key=lambda item: (-len(item[1]), item[0])
    ):
        if len(components) >= (2 if policy.require_two_horizontals else 1):
            return Stream(list(components.values())).copy(), key[0]
    raise ValueError("无完整水平分量：检查缺测、削波、采样率、响应单位/历元及水平通道")


def download(station, start, end):
    """An ML read is not ingestion: no capture lock, live status or spool writes."""
    from obspy import read
    from .sources import PROVIDERS, get

    response = get(
        PROVIDERS[station["provider"]] + "/fdsnws/dataselect/1/query",
        dict(
            net=station["network"],
            sta=station["station"],
            loc=station["location"] or "*",
            cha=station["channel"],
            start=str(start),
            end=str(end),
            nodata=404,
        ),
        timeout=45,
    )
    return read(io.BytesIO(response.content), format="MSEED")


def prepare_station(station, picks, event, policy, work, imported):
    from obspy import Stream, UTCDateTime
    from obspy.geodetics import gps2dist_azimuth
    from .edge.picker import skill_module

    s = min(
        (p for p in picks if p["phase"].startswith("S")),
        key=lambda p: (UTCDateTime(p["time"]), p["id"]),
    )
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
        raise ValueError("超出配置的 ML 最大震中距")
    width = skill_module().seedtools_width_time(distance / 111.19)
    start, end = UTCDateTime(s["time"]) - 0.5, UTCDateTime(s["time"]) + width
    inventory, response_ref, response_source = response_for(
        station, start - 30, end + 30, imported
    )
    stream = Stream()
    for ref in sorted(
        {p.get("waveform_path") for p in picks if p.get("waveform_path")}
    ):
        try:
            stream += read_waveform(ref)
        except (OSError, ValueError):
            continue
    source = "event evidence"
    try:
        selected, location = choose_stream(
            stream, station, start, end, inventory, policy
        )
    except ValueError:
        # Remote retrieval has its own timeout and cannot affect the capture process.
        downloaded = download(station, start - 30, end + 30)
        selected, location = choose_stream(
            downloaded, station, start, end, inventory, policy
        )
        source = "FDSN event window"
    selected.trim(start - 30, end + 30)
    path = (
        work
        / "waveforms"
        / (hashlib.sha256(station["id"].encode()).hexdigest()[:20] + ".mseed")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    selected.write(str(path), format="MSEED")
    return {
        "station": {
            **station,
            "station_id": f"{station['network']}.{station['station']}.{location}",
            "location": location,
        },
        "pick": {
            **s,
            "pick_id": s["id"],
            "network": station["network"],
            "station": station["station"],
            "location": location,
            "waveform_path": str(path),
        },
        "inventory": inventory,
        "evidence": {
            "station_id": station["id"],
            "response_ref": response_ref,
            "response_source": response_source,
            "waveform_source": source,
            "s_pick_id": s["id"],
            "s_phase": s["phase"],
            "s_time": s["time"],
            "channels": [t.id for t in selected],
        },
    }
