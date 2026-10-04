"""Immutable model IDs referencing content-addressed bytes shared by all workers."""

import hashlib
import json
import re
from pathlib import Path
from ..db import connect, transaction_lock, rows, one, now, audit
from .contract import validate_selection
from .upstream import status

PREFIX = "location:model:"


def register(path, model_id, name):
    from .models import load_checkpoint, predict
    from ..storage_refs import put_bytes
    from ..adapters.object_store import MAX_OBJECT_BYTES
    import numpy as np

    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", model_id) or not 1 <= len(name) <= 120:
        raise ValueError("模型 ID 仅允许字母、数字、横线、下划线；名称最多 120 字")
    path = Path(path)
    if path.stat().st_size > MAX_OBJECT_BYTES:
        raise ValueError("走时模型超过 128 MiB 上限")
    raw = path.read_bytes()
    model, contract, payload = load_checkpoint(raw)
    predict(
        model,
        contract,
        [np.mean(contract.receiver_bounds, axis=1)],
        [np.mean(contract.source_bounds, axis=1)],
    )
    record = {
        "id": model_id,
        "name": name,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "checkpoint_ref": put_bytes(raw),
        "contract": contract.model_dump(mode="json"),
        "architecture": contract.architecture,
        "bytes": len(raw),
        "registered_at": now(),
    }
    with connect() as con:
        transaction_lock(con, "location:models")
        old = con.execute(
            "SELECT value FROM state WHERE key=?", (PREFIX + model_id,)
        ).fetchone()
        if old:
            old = json.loads(old["value"])
            if old["sha256"] != record["sha256"]:
                raise ValueError(
                    "模型 ID 已绑定另一份权重；替换模型请使用新 ID，旧任务继续引用旧权重"
                )
            return old
        con.execute(
            "INSERT INTO state VALUES (?,?)", (PREFIX + model_id, json.dumps(record))
        )
        audit(
            con,
            "location-model",
            model_id,
            None,
            {k: v for k, v in record.items() if k != "checkpoint_ref"},
            "本地管理员导入走时模型",
        )
    return record


def listing():
    models = [
        json.loads(r["value"])
        for r in rows(
            "SELECT value FROM state WHERE key LIKE 'location:model:%' ORDER BY key"
        )
    ]
    return {
        "engine": status(),
        "models": [
            {k: v for k, v in m.items() if k != "checkpoint_ref"} for m in models
        ],
    }


def resolve(values):
    model_id = values[values["coordinate_mode"] + "_model_id"]
    row = one("SELECT value FROM state WHERE key=?", (PREFIX + model_id,))
    if not row:
        raise ValueError("请选择已导入的对应坐标类型走时模型")
    record = json.loads(row["value"])
    validate_selection(values, record)
    installed = status()
    if not installed["installed"] or not installed["projection_available"]:
        raise ValueError("请先安装 Bayes Location 及 requirements-location.txt")
    return record
