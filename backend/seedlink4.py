"""FDSN SeedLink 4, miniSEED 2/3 payloads, bounded packets and durable cursors.

Protocol: https://docs.fdsn.org/projects/seedlink/en/latest/protocol.html
The socket supplies backpressure; a packet is acknowledged only after disk IO.
"""

import io
import os
import socket
import struct
import time
from .config import settings
from .db import state, rows
from .sources import register_waveform

MAX_PACKET_BYTES = 4 * 1024 * 1024


def read_exact(sock, count):
    data = bytearray()
    while len(data) < count:
        part = sock.recv(count - len(data))
        if not part:
            raise ConnectionError("SeedLink 连接已关闭")
        data.extend(part)
    return bytes(data)


def line(sock):
    data = bytearray()
    while len(data) < 1024:
        data.extend(read_exact(sock, 1))
        if data.endswith(b"\n"):
            return data.decode("utf-8", errors="replace").strip()
    raise ValueError("SeedLink 响应行超过上限")


def command(sock, text):
    sock.sendall(text.encode("ascii") + b"\r\n")
    response = line(sock)
    if response != "OK":
        raise ValueError(f"SeedLink {text.split()[0]}: {response}")


def packet(sock):
    header = read_exact(sock, 17)
    if header[:2] != b"SE":
        raise ValueError("非法 SeedLink 4 数据包")
    size, sequence, name_length = struct.unpack("<IQB", header[4:])
    if size > MAX_PACKET_BYTES:
        raise ValueError("SeedLink 数据包超过 4 MB 上限")
    station_id = read_exact(sock, name_length).decode("ascii")
    payload = read_exact(sock, size)
    return header[2:4], station_id, sequence, payload


def run(args):
    from obspy import read, Stream
    from .collector import storage_guard, telemetry

    host, port = args.server.rsplit(":", 1)
    backoff, received, last_check = 2, 0, 0.0
    while True:
        stations = rows("SELECT * FROM stations WHERE enabled=1 ORDER BY id")
        if not stations:
            telemetry(mode="seedlink4", subscribed=0, received=received)
            time.sleep(5)
            continue
        mapping = {}
        for station in stations:
            mapping.setdefault(f"{station['network']}_{station['station']}", []).append(
                station
            )
        try:
            with socket.create_connection((host, int(port)), timeout=15) as sock:
                sock.settimeout(30)
                sock.sendall(b"HELLO\r\n")
                server = line(sock)
                line(sock)  # Consume the organization line before protocol negotiation.
                if "SLPROTO:4" not in server:
                    # Legacy servers use the ObsPy client implementation.
                    from .collector import seedlink3

                    return seedlink3(args)
                command(sock, "SLPROTO 4.0")
                for sid, entries in mapping.items():
                    command(sock, "STATION " + sid)
                    for station in entries:
                        pattern = (
                            (station["location"] or "*")
                            + "_"
                            + "_".join(station["channel"])
                        )
                        command(sock, "SELECT " + pattern + ".*D")
                    cursor = state("seedlink-cursor:" + args.server + ":" + sid)
                    command(
                        sock,
                        "DATA" + (" " + str(cursor["sequence"] + 1) if cursor else ""),
                    )
                sock.sendall(b"END\r\n")
                while True:
                    if time.monotonic() - last_check > 5:
                        storage_guard()
                        last_check = time.monotonic()
                        current = rows(
                            "SELECT * FROM stations WHERE enabled=1 ORDER BY id"
                        )
                        if [(s["id"], s["channel"]) for s in current] != [
                            (s["id"], s["channel"]) for s in stations
                        ]:
                            break
                        telemetry(
                            mode="seedlink4",
                            server=args.server,
                            subscribed=len(stations),
                            received=received,
                            dropped=0,
                        )
                    fmt, sid, sequence, payload = packet(sock)
                    if fmt == b"2D":
                        stream = read(io.BytesIO(payload), format="MSEED")
                    elif fmt == b"3D":
                        from pymseed import MS3Record, sourceid2nslc
                        from obspy import Trace, UTCDateTime

                        stream = Stream()
                        for record in MS3Record.from_buffer(payload, unpack_data=True):
                            net, sta, loc, cha = sourceid2nslc(record.sourceid)
                            stream += Trace(
                                record.np_datasamples.copy(),
                                header={
                                    "network": net,
                                    "station": sta,
                                    "location": loc,
                                    "channel": cha,
                                    "sampling_rate": record.samprate,
                                    "starttime": UTCDateTime(ns=record.starttime),
                                },
                            )
                        if stream:
                            raw_bucket = int(float(stream[0].stats.starttime) // 300)
                            with (
                                settings.data_dir
                                / "waveforms"
                                / f"{sid}-{raw_bucket}.raw.mseed3"
                            ).open("ab") as raw:
                                raw.write(payload)
                                raw.flush()
                                os.fsync(raw.fileno())
                    else:
                        raise ValueError(f"未请求的 SeedLink payload {fmt!r}")
                    for trace in stream:
                        matches = [
                            s
                            for s in mapping.get(sid, [])
                            if not s["location"]
                            or s["location"] == trace.stats.location
                        ]
                        if not matches:
                            raise ValueError("SeedLink 返回未订阅的台站/位置码")
                        bucket = int(float(trace.stats.starttime) // 300)
                        path = (
                            settings.data_dir
                            / "waveforms"
                            / f"{trace.id}-{bucket}.mseed"
                        )
                        buffer = io.BytesIO()
                        single = Stream([trace])
                        single.write(buffer, format="MSEED")
                        with path.open("ab") as output:
                            output.write(buffer.getvalue())
                            output.flush()
                            os.fsync(output.fileno())
                        for station in matches:
                            register_waveform(
                                path, single, station["id"], "SeedLink4", True
                            )
                    # Crash between append and cursor save can replay a packet; ObsPy merge
                    # removes identical overlaps when reading the append-only archive.
                    state(
                        "seedlink-cursor:" + args.server + ":" + sid,
                        {"sequence": sequence},
                    )
                    received += 1
                    backoff = 2
        except Exception as exc:
            telemetry(
                mode="seedlink4",
                server=args.server,
                error=str(exc),
                received=received,
                reconnect_in=backoff,
            )
            time.sleep(backoff)
            backoff = min(60, backoff * 2)
