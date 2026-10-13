"""Explicit catalog quality gates; classification never fabricates a trained result."""

import json
import math
from ..db import connect, one, rows, now
from ..job_leases import fence
from ..science_config import ScienceConfig


def assess(event, picks, policy):
    stations = {p["station_id"] for p in picks if p["station_id"]}
    checks = []

    def check(name, value, passed):
        checks.append(
            {
                "name": name,
                "value": value,
                "status": "unknown"
                if passed is None
                else "pass"
                if passed
                else "review",
            }
        )

    check(
        "station_coverage", len(stations), len(stations) >= policy.quality_min_stations
    )
    check("phase_count", len(picks), len(picks) >= policy.quality_min_picks)
    rms = event.get("rms")
    check(
        "residual_rms_s",
        rms,
        None
        if rms is None
        else math.isfinite(rms) and 0 <= rms <= policy.quality_max_rms_s,
    )
    gap = event.get("azimuth_gap")
    check(
        "azimuth_gap_deg",
        gap,
        None
        if gap is None
        else math.isfinite(gap) and gap <= policy.quality_max_azimuth_gap,
    )
    qc = json.loads(event.get("provenance") or "{}").get("qc", [])
    check("location_flags", qc, not qc)
    duplicates = len(picks) - len(
        {(p["station_id"], p["phase"], p["time"]) for p in picks}
    )
    check("duplicate_picks", duplicates, duplicates == 0)
    status = (
        "insufficient"
        if len(stations) < policy.quality_min_stations
        else "needs_review"
        if any(c["status"] != "pass" for c in checks)
        else "pass"
    )
    return {
        "status": status,
        "checks": checks,
        "notice": "自动质量门槛结果；事件是否确认由人工复核决定",
    }


def run(job_id, data, progress):
    event = one("SELECT * FROM events WHERE id=?", (data["event_id"],))
    if not event or event["version"] != data["version"]:
        return {"status": "superseded"}
    policy = ScienceConfig.model_validate(
        data["_configuration"]["config"].get("science", {})
    )
    picks = rows(
        "SELECT * FROM picks WHERE event_id=? ORDER BY time LIMIT 256", (event["id"],)
    )
    report = assess(event, picks, policy)
    report.update(
        configuration_revision=data["_configuration"]["revision"],
        classification={"label": "unknown", "source": "untrained", "probability": None},
    )
    label = one("SELECT * FROM event_labels WHERE event_id=?", (event["id"],))
    if label and label["event_version"] == event["version"]:
        report["classification"] = {
            "label": label["label"],
            "source": "manual",
            "probability": None,
        }
    elif policy.classification_model_id:
        progress("波形特征与事件分类")
        from .features import event_features
        from .models import classify

        values = event_features(picks, progress)
        report["classification"] = classify(
            policy.classification_model_id,
            values,
            policy.classification_min_probability,
        )
    with connect() as con:
        fence(con)
        from ..db import transaction_lock

        transaction_lock(con, "event-science:" + event["id"])
        from ..adapters.database import dialect

        current = con.execute(
            "SELECT version FROM events WHERE id=?"
            + (" FOR UPDATE" if dialect(con).distributed else ""),
            (event["id"],),
        ).fetchone()
        if not current or current["version"] != event["version"]:
            return {"status": "superseded"}
        con.execute(
            "INSERT INTO event_assessments VALUES (?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET event_version=excluded.event_version,report=excluded.report,created_at=excluded.created_at",
            (
                event["id"],
                event["version"],
                json.dumps(report, ensure_ascii=False),
                now(),
            ),
        )
        con.execute(
            "INSERT INTO event_science_index VALUES (?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET event_version=excluded.event_version,quality=excluded.quality,label=excluded.label",
            (
                event["id"],
                event["version"],
                report["status"],
                report["classification"]["label"],
            ),
        )
    return report
