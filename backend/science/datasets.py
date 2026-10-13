"""Reviewed manual arrivals become immutable, versioned training evidence."""

import hashlib
import io
import json
import numpy as np
from ..db import connect, rows, now
from ..job_leases import fence, workdir
from ..storage_refs import put_bytes
from .features import window, features, RATE, SAMPLES


def export(job_id, data, progress):
    events = rows(
        "SELECT * FROM events WHERE status='reviewed' ORDER BY origin_time DESC LIMIT ?",
        (data["max_events"],),
    )
    metadata = []
    waves = []
    targets = []
    classification = []
    skipped = []
    for event in events:
        progress("导出已复核事件 " + event["id"])
        picks = rows(
            "SELECT * FROM picks WHERE event_id=? AND method='manual' ORDER BY time LIMIT 64",
            (event["id"],),
        )
        usable = []
        for pick in picks:
            progress("导出人工震相 " + pick["id"])
            if len(metadata) >= 2000:
                break
            jitter = (
                int(hashlib.sha256(pick["id"].encode()).hexdigest()[:8], 16)
                / (2**32 - 1)
                - 0.5
            ) * 1.0
            try:
                values = window(pick, jitter)
                # Content-addressed snapshots decouple training from rotating raw archives.
                buf = io.BytesIO()
                np.save(buf, values, allow_pickle=False)
                reference = put_bytes(buf.getvalue())
                metadata.append(
                    {
                        "event_id": event["id"],
                        "event_version": event["version"],
                        "pick_id": pick["id"],
                        "pick_version": pick["version"],
                        "phase": pick["phase"],
                        "time": pick["time"],
                        "waveform": reference,
                        "anchor_shift_s": jitter,
                    }
                )
                waves.append(values)
                targets.append(round(SAMPLES / 2 - jitter * RATE))
                # Classification must use the same centered windows as production.
                usable.append(features(window(pick)))
            except (ValueError, OSError) as exc:
                if len(skipped) < 100:
                    skipped.append({"pick_id": pick["id"], "reason": str(exc)[:200]})
        labels = rows(
            "SELECT label,event_version FROM event_labels WHERE event_id=?",
            (event["id"],),
        )
        if (
            usable
            and labels
            and labels[0]["event_version"] == event["version"]
            and labels[0]["label"] != "unknown"
        ):
            classification.append(
                {
                    "event_id": event["id"],
                    "event_version": event["version"],
                    "label": labels[0]["label"],
                    "features": np.median(usable[:16], axis=0).tolist(),
                }
            )
    if not waves:
        raise ValueError(
            "没有可导出的已复核人工震相及完整波形；自动拾取和外部目录不会冒充训练标签"
        )
    output = io.BytesIO()
    np.savez_compressed(
        output, waves=np.stack(waves), targets=np.array(targets, np.int64)
    )
    payload = {
        "schema": 1,
        "samples": metadata,
        "arrays": put_bytes(output.getvalue()),
        "classification": classification,
        "contract": {"rate": RATE, "samples": SAMPLES, "version": 1},
        "skipped": skipped,
    }
    manifest = put_bytes(json.dumps(payload, ensure_ascii=False).encode())
    did = "dataset-" + hashlib.sha256(manifest.encode()).hexdigest()[:20]
    summary = {
        "manual_picks": len(metadata),
        "events": len({p["event_id"] for p in metadata}),
        "classification_events": len(classification),
        "skipped": len(skipped),
        "schema": 1,
        "phase_source": "reviewed-manual-only",
    }
    work = workdir(job_id)
    work.mkdir(parents=True, exist_ok=True)
    (work / "dataset.json").write_text(
        json.dumps(
            {"id": did, "summary": summary, "manifest": manifest}, ensure_ascii=False
        )
    )
    with connect() as con:
        fence(con)
        # A dataset snapshot is accepted only if all annotations are still reviewed
        # at the captured revisions. Concurrent changes require a fresh export.
        for event in events:
            if not any(p["event_id"] == event["id"] for p in metadata):
                continue
            row = con.execute(
                "SELECT version,status FROM events WHERE id=?", (event["id"],)
            ).fetchone()
            if (
                not row
                or row["version"] != event["version"]
                or row["status"] != "reviewed"
            ):
                raise ValueError("导出期间标注版本发生变化，请重新导出")
        con.execute(
            "INSERT INTO training_datasets VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
            (did, manifest, json.dumps(summary), now()),
        )
    return {"id": did, **summary}
