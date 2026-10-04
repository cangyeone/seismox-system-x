"""Machine-independent station progress, including unresolved overlap probabilities."""

import json
from ..db import connect, one, transaction_lock
from ..adapters.database import dialect
from .sliding import SlidingStation, WindowSpec


def read(station_id):
    row = one(
        "SELECT contract,checkpoint FROM stream_checkpoints WHERE station_id=?",
        (station_id,),
    )
    return {k: json.loads(row[k]) for k in ("contract", "checkpoint")} if row else None


def save(con, station_id, contract, checkpoint, watermark):
    con.execute(
        "INSERT INTO stream_checkpoints VALUES (?,?,?,?,?) ON CONFLICT(station_id) DO UPDATE SET contract=excluded.contract,checkpoint=excluded.checkpoint,watermark=excluded.watermark,updated_at=excluded.updated_at",
        (
            station_id,
            json.dumps(contract),
            json.dumps(checkpoint),
            watermark,
            dialect(con).clock(con),
        ),
    )


def migrate():
    """One atomic, repeatable migration of legacy node-specific station cursors."""
    with connect() as con:
        transaction_lock(con, "stream-checkpoint-migration")
        if con.execute(
            "SELECT 1 FROM state WHERE key='stream:checkpoint-migration:v1'"
        ).fetchone():
            return
        saved = {}
        for row in con.execute(
            "SELECT key,value FROM state WHERE key LIKE 'picking:v1:%'"
        ).fetchall():
            sid = row["key"].split(":", 3)[-1]
            value = json.loads(row["value"])
            if sid not in saved or value.get("updated_at", "") > saved[sid].get(
                "updated_at", ""
            ):
                saved[sid] = value
        for sid, value in saved.items():
            if con.execute(
                "SELECT 1 FROM stream_checkpoints WHERE station_id=?", (sid,)
            ).fetchone():
                continue
            contract = value["contract"]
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
            buffer = SlidingStation(spec, value["checkpoint"])
            watermark = buffer.watermark
            save(
                con,
                sid,
                contract,
                value["checkpoint"],
                None
                if watermark is None
                else watermark / spec.sample_rate + spec.time_offset,
            )
        con.execute(
            "INSERT INTO state VALUES ('stream:checkpoint-migration:v1','true')"
        )
