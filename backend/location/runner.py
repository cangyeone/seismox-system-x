"""Isolated Bayesian runs using the upstream initializer and unchanged Gibbs/MH kernel."""

import argparse
import csv
from datetime import datetime, timezone, timedelta
import hashlib
import json
from pathlib import Path
import numpy as np
from .contract import validate_selection
from .coordinates import Coordinates, within
from .upstream import load, REVISION


class RegionalCoverageError(ValueError):
    """This event cannot be solved within the layered model's physical domain."""


def timestamp(value):
    when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError("到时必须包含 UTC 时区")
    return when.astimezone(timezone.utc)


def prepare(stations, picks, values, *, fallback=None):
    station_index = {s["station_id"]: s for s in stations}
    if len(station_index) != len(stations):
        raise ValueError("台站 ID 重复")
    grouped = {}
    allowed = (
        {"P", "S"}
        if values["phase_policy"] == "ps_only"
        else {"P", "S", "Pg", "Pn", "Sg", "Sn"}
    )
    for p in picks:
        phase = p["phase"]
        if phase not in allowed:
            raise ValueError(
                "当前模型只接收 P/S；需选择经过确认的首波转换策略才能使用 Pg/Pn/Sg/Sn"
            )
        sid = p.get("station_id") or ".".join(
            p[k] for k in ("network", "station", "location")
        )
        if sid not in station_index:
            raise ValueError("拾取引用未知台站")
        key = p["event_id"]
        if not key:
            raise ValueError("定位需要已关联的事件 ID")
        grouped.setdefault(key, []).append(
            {
                **p,
                "station_id": sid,
                "arrival": timestamp(p["time"]),
                "target_phase": phase[0],
            }
        )
    result = []
    for eid, group in sorted(grouped.items()):
        selected = {}
        for p in sorted(
            group, key=lambda p: (p["arrival"], p.get("pick_id", p.get("id", "")))
        ):
            key = (p["station_id"], p["target_phase"])
            if key in selected and values["phase_policy"] == "ps_only":
                raise ValueError("同一事件/台站的 P 或 S 到时重复，请先复核")
            selected.setdefault(key, p)
        used = list(selected.values())
        ids = sorted({p["station_id"] for p in used})
        if len(ids) < 3 or len(used) < values["min_picks"]:
            reason = "震相转换后不足 3 台或不足定位最少震相数"
            if fallback is None:
                raise ValueError(reason)
            fallback[eid] = reason
            continue
        reference = min(p["arrival"] for p in used)
        arrivals = np.full((len(ids), 2), -12345.0, dtype=np.float32)
        for p in used:
            seconds = (p["arrival"] - reference).total_seconds()
            if abs(seconds) > 7200:
                raise ValueError("单事件到时跨度超过 2 小时，请检查关联")
            arrivals[
                ids.index(p["station_id"]), 0 if p["target_phase"] == "P" else 1
            ] = seconds
        geographic = np.array(
            [
                [
                    float(station_index[s]["longitude"]),
                    float(station_index[s]["latitude"]),
                    -float(station_index[s]["elevation_m"]) / 1000,
                ]
                for s in ids
            ]
        )
        result.append(
            {
                "event_id": eid,
                "station_ids": ids,
                "reference": reference,
                "tp": arrivals[:, 0],
                "ts": arrivals[:, 1],
                "geographic": geographic,
                "used_picks": len(used),
                "input_picks": len(group),
                "phase_choices": [
                    {
                        "station_id": p["station_id"],
                        "phase": p["phase"],
                        "target_phase": p["target_phase"],
                        "pick_id": p.get("pick_id", p.get("id", "")),
                    }
                    for p in used
                ],
            }
        )
    return result


def split_rhat(chains):
    # Classical split R-hat, exactly the estimator exposed by upstream workflow.
    n = chains.shape[1] // 2
    if len(chains) < 2 or n < 2:
        return np.full(chains.shape[2:], np.nan)
    split = np.concatenate([chains[:, :n], chains[:, -n:]], axis=0).astype(float)
    w = split.var(axis=1, ddof=1).mean(axis=0)
    b = n * split.mean(axis=1).var(axis=0, ddof=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(w > 0, np.sqrt(((n - 1) / n * w + b / n) / w), np.inf)


def layered_input(contract, event, values):
    from .layered import MAX_DISTANCE_KM

    geographic = event["geographic"]
    if contract.coordinate_mode == "geographic" and np.ptp(geographic[:, 0]) > 180:
        raise RegionalCoverageError("层状经纬度定位跨越日期线，须使用匹配的区域投影")
    coords = Coordinates(contract, geographic_center=geographic.mean(axis=0))
    try:
        receivers = coords.from_geographic(geographic, station=True)
    except ValueError as exc:
        raise RegionalCoverageError("台站超出层状走时模型的坐标或高程范围") from exc
    if contract.coordinate_mode == "projected":
        coords.offset[:2] = receivers[:, :2].mean(axis=0)
    bounds = coords.solver_bounds(values["min_depth"], values["max_depth"])
    station_xy = coords.to_solver(receivers)[:, :2]
    lower, upper = station_xy.min(axis=0), station_xy.max(axis=0)
    bounds[:2, 0] = np.maximum(bounds[:2, 0], lower - 45)
    bounds[:2, 1] = np.minimum(bounds[:2, 1], upper + 45)
    # A conservative distance bound for all receiver-to-search-box pairs.
    farthest = np.maximum(bounds[:2, 1] - lower, upper - bounds[:2, 0])
    if contract.coordinate_mode == "geographic":
        lonlat = coords.from_solver(bounds.T)[:, :2]
        lat_low = min(lonlat[0, 1], geographic[:, 1].min())
        lat_high = max(lonlat[1, 1], geographic[:, 1].max())
        nearest_equator = np.clip(0.0, lat_low, lat_high)
        farthest *= (
            111.2
            * np.array([np.cos(np.deg2rad(nearest_equator)), 1])
            / coords.scale[:2]
        )
    if (
        np.any(bounds[:, 0] >= bounds[:, 1])
        or np.linalg.norm(farthest) > MAX_DISTANCE_KM
    ):
        raise RegionalCoverageError("区域搜索窗超出层状走时的 600 km 震中距范围")
    return coords, receivers, bounds


def infer_event(model, contract, event, values, folder):
    import torch
    from .models import SamplerModel

    locator, multistart = load()
    if contract.layer_profile:
        coords, receivers, bounds = layered_input(contract, event, values)
    else:
        coords = Coordinates(contract)
        receivers = coords.from_geographic(event["geographic"], station=True)
        bounds = coords.solver_bounds(values["min_depth"], values["max_depth"])
    xr = coords.to_solver(receivers).astype(np.float32)
    wrapped = SamplerModel(model, coords).to(next(model.parameters()).device).eval()
    ids = np.zeros(len(xr), dtype=np.int64)
    common = dict(
        model=wrapped, xr=xr, tp=event["tp"], ts=event["ts"], event_ids=ids, n_events=1
    )
    seed = values["seed"] + int(
        hashlib.sha256(event["event_id"].encode()).hexdigest()[:6], 16
    )
    initial = multistart.run_multistart_initializer(
        **common,
        seed=seed,
        pool_size=values["pool_size"],
        candidate_strategy="hybrid",
        refine_top_k=values["refine_top"],
        return_ranks=min(3, values["refine_top"]),
        steps=values["init_steps"],
        x_bounds=tuple(bounds[0]),
        y_bounds=tuple(bounds[1]),
        z_bounds=tuple(bounds[2]),
    )
    chains = []
    for chain in range(values["chains"]):
        chains.append(
            locator.run_sampler(
                **common,
                xs_init=initial["ranked_sources"][0],
                t0_init=initial["ranked_t0"][0],
                mode=values["residual_model"],
                seed=seed + chain + 1,
                n_samples=values["samples"],
                burn=values["burn"],
                thin=values["thin"],
                physical_bounds=tuple(map(tuple, bounds)),
                nu=values["student_nu"],
                prop_scale=values["proposal_km"],
                verbose=False,
            )
        )
    solver_draws = np.stack([c["xs_samples"][:, 0] for c in chains])
    t0 = np.stack([c["t0_samples"][:, 0] for c in chains])
    draws = coords.from_solver(solver_draws)
    flat = draws.reshape(-1, 3)
    within(flat, contract.source_bounds, "后验震源")
    mean = flat.mean(axis=0)
    geo = coords.to_geographic(mean[None])[0]
    q05, q95 = np.quantile(flat, [0.05, 0.95], axis=0)
    solver_q = np.quantile(solver_draws.reshape(-1, 3), [0.05, 0.95], axis=0)
    rhat = split_rhat(np.concatenate([solver_draws, t0[..., None]], axis=-1))
    with torch.no_grad():
        pred = (
            model(
                torch.tensor(
                    receivers,
                    dtype=torch.float32,
                    device=next(model.parameters()).device,
                ),
                torch.tensor(
                    np.tile(mean, (len(receivers), 1)),
                    dtype=torch.float32,
                    device=next(model.parameters()).device,
                ),
            )
            .cpu()
            .numpy()
        )
    observed = np.column_stack([event["tp"], event["ts"]])
    mask = observed != locator.MISSING
    residual = (observed - pred - t0.mean())[mask]
    if not np.isfinite(residual).all():
        raise ValueError("后验走时结果非有限")
    widths = q95 - q05
    diagnostics = {
        "coordinate_mode": contract.coordinate_mode,
        "coordinate_mean": mean.tolist(),
        "coordinate_units": contract.units,
        "q05": q05.tolist(),
        "q95": q95.tolist(),
        "width90": widths.tolist(),
        "horizontal_width90_km": float(np.hypot(*(solver_q[1] - solver_q[0])[:2])),
        "depth_width90_km": float(widths[2]),
        "rhat_split": [float(x) if np.isfinite(x) else None for x in rhat],
        "acceptance_rate": float(np.mean([c["acceptance_rate"][0] for c in chains])),
        "retained_draws": len(flat),
        "used_picks": event["used_picks"],
        "excluded_picks": event["input_picks"] - event["used_picks"],
        "phase_policy": values["phase_policy"],
        "projection": contract.projection.canonical() if contract.projection else None,
        "depth_datum": contract.depth_datum,
        "layer_profile": contract.layer_profile,
        "event_batching": "one event per run; phase mixture probabilities not shared between events",
        "solver_frame": "projected-km"
        if contract.coordinate_mode == "projected"
        else "local WGS84 affine degree scaling (not a travel-time projection)",
        "uncertainty_definition": "central 90% marginal full width; geographic horizontal km width is a local chart approximation",
        "qc": (
            ["链间收敛未通过（经典 split R-hat > 1.1 或不可用）"]
            if np.any(~np.isfinite(rhat)) or np.max(rhat) > 1.1
            else []
        ),
    }
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=False)
    np.savez_compressed(
        folder / "posterior.npz",
        coordinates=draws,
        t0_s=t0,
        solver_coordinates_km=solver_draws,
        **{
            f"inlier_{p}": np.stack([c[f"inlier_probability_{p}"] for c in chains])
            for p in ("p", "s")
        },
    )
    (folder / "diagnostics.json").write_text(
        json.dumps(
            {
                **diagnostics,
                "phase_choices": event["phase_choices"],
                "seeds": [seed + i + 1 for i in range(values["chains"])],
            },
            ensure_ascii=False,
            allow_nan=False,
        )
    )
    return {
        "event_id": event["event_id"],
        "origin_time": (event["reference"] + timedelta(seconds=float(t0.mean())))
        .isoformat()
        .replace("+00:00", "Z"),
        "longitude": float(geo[0]),
        "latitude": float(geo[1]),
        "depth_km": float(geo[2]),
        "rms": float(np.sqrt(np.mean(residual**2))),
        "location_detail": diagnostics,
        "artifact_folder": str(folder),
    }


def execute(request):
    from ..storage_refs import read_bytes, put_file
    from .models import load_checkpoint

    locator, _ = load()
    torch_device = locator.require_device(request["values"]["device"])
    record = request["model"]
    contract = validate_selection(request["values"], record)
    raw = read_bytes(record["checkpoint_ref"])
    if hashlib.sha256(raw).hexdigest() != record["sha256"]:
        raise ValueError("任务绑定的走时模型哈希不匹配")
    model, embedded, _ = load_checkpoint(raw, torch_device)
    if embedded != contract:
        raise ValueError("走时模型元数据不匹配")

    def read_csv(path):
        with open(path, newline="") as handle:
            return list(csv.DictReader(handle))

    fallback = {} if contract.layer_profile else None
    events = prepare(
        read_csv(request["stations"]),
        read_csv(request["picks"]),
        request["values"],
        fallback=fallback,
    )
    out = Path(request["output"])
    results = []
    for i, event in enumerate(events):
        try:
            row = infer_event(
                model, contract, event, request["values"], out / f"event-{i:04d}"
            )
        except RegionalCoverageError as exc:
            fallback[event["event_id"]] = str(exc)
            continue
        folder = Path(row.pop("artifact_folder"))
        row["location_detail"].update(
            model_id=record["id"],
            model_name=record["name"],
            model_sha256=record["sha256"],
            upstream_revision=REVISION,
            posterior_ref=put_file(folder / "posterior.npz"),
            diagnostics_ref=put_file(folder / "diagnostics.json"),
        )
        results.append(row)
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, allow_nan=False)
    )
    if fallback is not None:
        (out / "fallback.json").write_text(json.dumps(fallback, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True)
    args = parser.parse_args()
    execute(json.loads(Path(args.request).read_text()))
