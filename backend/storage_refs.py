"""Portable evidence references; absolute paths are accepted only for local legacy data."""

import hashlib
import io
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from .adapters.object_store import object_store, MAX_OBJECT_BYTES
from .config import settings


def put_bytes(data):
    return "sxobj:///" + object_store().put(data)


def put_file(path):
    path = Path(path)
    if path.stat().st_size > MAX_OBJECT_BYTES:
        raise ValueError("Evidence file exceeds object limit")
    return put_bytes(path.read_bytes())


def capture_reference(path):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", settings.node_id):
        raise ValueError(
            "node_id must be a stable, unique, URL-safe deployment identifier"
        )
    path = Path(path).resolve()
    if not path.is_relative_to((settings.data_dir / "waveforms").resolve()):
        raise ValueError("Capture reference outside waveform buffer")
    return (
        f"sxcap://{settings.node_id}/"
        + path.relative_to(settings.data_dir.resolve()).as_posix()
    )


def local_path(reference):
    reference = str(reference)
    parsed = urlsplit(reference)
    if parsed.scheme == "sxcap":
        if parsed.netloc != settings.node_id:
            raise OSError(
                "Capture belongs to another node; configure shared object storage"
            )
        path = (settings.data_dir / parsed.path.lstrip("/")).resolve()
        allowed = (settings.data_dir / "waveforms").resolve()
    elif not parsed.scheme:
        path, allowed = Path(reference).resolve(), settings.data_dir.resolve()
    else:
        raise ValueError("Reference is not a local file")
    if parsed.query or parsed.fragment or not path.is_relative_to(allowed):
        raise ValueError("Evidence reference escaped configured storage")
    return path


def read_bytes(reference, offset=0, length=None):
    if offset < 0 or (length is not None and (length < 0 or length > MAX_OBJECT_BYTES)):
        raise ValueError("Invalid evidence range")
    if str(reference).startswith("sxobj:///"):
        data = object_store().read(str(reference)[len("sxobj:///") :])
        return data[offset:] if length is None else data[offset : offset + length]
    path = local_path(reference)
    with path.open("rb") as source:
        if length is None and path.stat().st_size - offset > MAX_OBJECT_BYTES:
            raise ValueError("Evidence exceeds object limit")
        source.seek(offset)
        return source.read(MAX_OBJECT_BYTES + 1 if length is None else length)


def read_waveform(reference, **kwargs):
    from obspy import read

    if str(reference).startswith("sxobj:///"):
        return read(io.BytesIO(read_bytes(reference)), format="MSEED", **kwargs)
    try:
        path = local_path(reference)
    except ValueError:
        if Path(str(reference)).is_absolute():
            raise FileNotFoundError("Legacy evidence belongs to another deployment root") from None
        raise
    try:
        return read(str(path), format="MSEED", **kwargs)
    except FileNotFoundError:
        if not path.is_relative_to((settings.data_dir / "waveforms").resolve()):
            raise
        from .waveform_archive import read_archived
        return read(io.BytesIO(read_archived(path)), format="MSEED", **kwargs)


def relay_waveform(payload):
    """Transform a collector's local outbox at publication, outside its capture loop.

    S3 failure leaves that outbox unacknowledged and cannot stall byte ingestion.
    Local references retain range checksums while the 5-minute file is appended.
    """
    result = dict(payload)
    replacements, segments = {}, {}
    for name, segment in payload["segments"].items():
        if settings.object_backend == "s3":
            data = read_bytes(name, segment["offset"], segment["length"])
            if (
                len(data) != segment["length"]
                or hashlib.sha256(data).hexdigest() != segment["sha256"]
            ):
                raise ValueError("Capture range checksum mismatch before object upload")
            reference = put_bytes(data)
            segments[reference] = {**segment, "offset": 0}
        else:
            reference = name if name.startswith("sxcap://") else capture_reference(name)
            segments[reference] = segment
        replacements[name] = reference
    result["segments"] = segments
    result["indexes"] = [[replacements[r[0]], *r[1:]] for r in payload["indexes"]]
    result["capture_node"] = settings.node_id
    return result


def pack_picks(picks, station_ids):
    """Only inputs for one regional task cross the worker boundary."""
    selected, uploaded = [], {}
    for pick in picks:
        if f"{pick['network']}.{pick['station']}.{pick['location']}" not in station_ids:
            continue
        source = pick["waveform_path"]
        if source not in uploaded:
            uploaded[source] = put_file(local_path(source))
        selected.append({**pick, "waveform_path": uploaded[source]})
    return put_bytes(
        json.dumps({"schema": 1, "picks": selected}, separators=(",", ":")).encode()
    )


def unpack_picks(reference, wave_dir):
    manifest = json.loads(read_bytes(reference))
    if manifest.get("schema") != 1 or len(manifest.get("picks", [])) > 100000:
        raise ValueError("Unsupported scientific input bundle")
    picks = []
    for pick in manifest["picks"]:
        ref = pick["waveform_path"]
        if not ref.startswith("sxobj:///"):
            raise ValueError("Scientific bundle contains a non-object reference")
        target = Path(wave_dir) / (hashlib.sha256(ref.encode()).hexdigest() + ".mseed")
        if not target.exists():
            target.write_bytes(read_bytes(ref))
        picks.append({**pick, "waveform_path": str(target)})
    return picks


def archive_run(work):
    work = Path(work)
    files = {}
    total = 0
    for path in sorted(work.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        total += path.stat().st_size
        if total > 1024**3 or len(files) >= 10000:
            raise ValueError("Scientific artifact set exceeds bounded archive budget")
        files[path.relative_to(work).as_posix()] = put_file(path)
    return put_bytes(json.dumps({"schema": 1, "files": files}).encode())
