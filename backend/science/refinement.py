"""Bounded second-stage onset refinement; original picks remain explicit evidence."""

import json
import numpy as np
from ..db import connect, one, rows, now, audit
from ..job_leases import fence, workdir
from ..science_config import ScienceConfig
from .features import window, normalize, snr, RATE, SAMPLES


def aic_index(values, phase, maximum_shift):
    x = np.asarray(
        values[2]
        if phase.startswith("P")
        else np.sqrt(np.sum(values[:2] ** 2, axis=0)),
        np.float64,
    )
    # Variance change-point AIC; no bandpass/highpass/lowpass is applied.
    n = len(x)
    k = np.arange(1, n, dtype=np.float64)
    s = np.cumsum(x)
    q = np.cumsum(x * x)
    before = np.maximum(q[:-1] / k - (s[:-1] / k) ** 2, 1e-20)
    after = np.maximum(
        (q[-1] - q[:-1]) / (n - k) - ((s[-1] - s[:-1]) / (n - k)) ** 2, 1e-20
    )
    aic = k * np.log(before) + (n - k - 1) * np.log(after)
    radius = max(1, round(maximum_shift * RATE))
    center = n // 2
    left, right = max(2, center - radius), min(n - 2, center + radius)
    return left + int(np.argmin(aic[left - 1 : right]))


def calculate(pick, policy, model=None):
    values = window(pick)
    radius = round(policy.refinement_max_shift_s * RATE)
    if model is None:
        index = aic_index(values, pick["phase"], policy.refinement_max_shift_s)
    else:
        import torch

        with torch.inference_mode():
            logits = model(torch.from_numpy(normalize(values)[None])).numpy()[0]
        lo, hi = SAMPLES // 2 - radius, SAMPLES // 2 + radius + 1
        index = lo + int(np.argmax(logits[lo:hi]))
    delta = (index - SAMPLES // 2) / RATE
    ratio = snr(values, index, pick["phase"])
    accepted = (
        abs(delta) < policy.refinement_max_shift_s - 0.5 / RATE
        and ratio >= policy.refinement_min_snr
    )
    from obspy import UTCDateTime

    return {
        "pick_id": pick["id"],
        "pick_version": pick["version"],
        "original_time": pick["time"],
        "time": str(UTCDateTime(pick["time"]) + delta),
        "shift_s": delta,
        "snr": ratio,
        "accepted": accepted,
        "reason": "通过精修门槛" if accepted else "信噪比不足或精修落在边界",
    }


def run(job_id, data, progress):
    event = one("SELECT * FROM events WHERE id=?", (data["event_id"],))
    if (
        not event
        or event["version"] != data["version"]
        or event["status"] != "candidate"
    ):
        return {"status": "superseded"}
    policy = ScienceConfig.model_validate(
        data["_configuration"]["config"].get("science", {})
    )
    model = None
    if policy.refinement_method == "cnn":
        from .models import load_refiner

        model = load_refiner(policy.refinement_model_id)
    picks = rows(
        "SELECT * FROM picks WHERE event_id=? ORDER BY time LIMIT 64", (event["id"],)
    )
    proposals = []
    for pick in picks:
        if pick["method"] == "manual":
            proposals.append(
                {"pick_id": pick["id"], "accepted": False, "reason": "保留人工标注"}
            )
            continue
        progress("精修震相 " + pick["station_id"])
        try:
            proposals.append(calculate(pick, policy, model))
        except (OSError, ValueError) as exc:
            proposals.append(
                {"pick_id": pick["id"], "accepted": False, "reason": str(exc)[:200]}
            )
    report = {
        "status": "ready",
        "method": policy.refinement_method,
        "model_id": policy.refinement_model_id,
        "count": sum(p["accepted"] for p in proposals),
        "applied": False,
        "proposals": proposals,
    }
    work = workdir(job_id)
    work.mkdir(parents=True, exist_ok=True)
    (work / "refinement.json").write_text(json.dumps(report, ensure_ascii=False))
    with connect() as con:
        fence(con)
        # Lock the event before reads/writes in PostgreSQL; SQLite transaction lock
        # prevents a revision racing this multi-pick update.
        from ..db import transaction_lock

        transaction_lock(con, "event-science:" + event["id"])
        from ..adapters.database import dialect

        latest = con.execute(
            "SELECT version,status FROM events WHERE id=?"
            + (" FOR UPDATE" if dialect(con).distributed else ""),
            (event["id"],),
        ).fetchone()
        if (
            not latest
            or latest["version"] != event["version"]
            or latest["status"] != "candidate"
        ):
            return {"status": "superseded"}
        applied = 0
        if policy.refinement_apply:
            for proposal in proposals:
                if not proposal["accepted"]:
                    continue
                old = next(p for p in picks if p["id"] == proposal["pick_id"])
                changed = con.execute(
                    "UPDATE picks SET time=?,method=?,version=version+1,residual_s=NULL WHERE id=? AND version=? AND method!='manual'",
                    (
                        proposal["time"],
                        "fine-" + policy.refinement_method,
                        old["id"],
                        old["version"],
                    ),
                ).rowcount
                if changed:
                    audit(
                        con,
                        "pick",
                        old["id"],
                        old,
                        proposal,
                        "独立精修；原始到时保留于报告",
                    )
                    applied += 1
            if applied:
                provenance = json.loads(event.get("provenance") or "{}")
                provenance["location_stale"] = True
                provenance["qc"] = list(provenance.get("qc", [])) + [
                    "震相已精修，需重新定位"
                ]
                con.execute(
                    "UPDATE events SET version=version+1,rms=NULL,provenance=?,updated_at=? WHERE id=? AND version=?",
                    (
                        json.dumps(provenance, ensure_ascii=False),
                        now(),
                        event["id"],
                        event["version"],
                    ),
                )
                event["version"] += 1
                report["applied"] = True
                report["location_stale"] = True
        con.execute(
            "INSERT INTO phase_refinements VALUES (?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET event_version=excluded.event_version,report=excluded.report,created_at=excluded.created_at",
            (
                event["id"],
                event["version"],
                json.dumps(report, ensure_ascii=False),
                now(),
            ),
        )
        from .requests import request_updates

        request_updates(con, event["id"], data["_configuration"])
    (work / "refinement.json").write_text(json.dumps(report, ensure_ascii=False))
    return report
