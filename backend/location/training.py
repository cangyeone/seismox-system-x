"""Independent geographic/projected training; source-separated validation, no synthetic production weights."""

import json
import hashlib
from pathlib import Path
import numpy as np
import torch
from .contract import ModelContract
from .coordinates import within
from .models import make_model, load_checkpoint
from .upstream import load


def pairs(path, contract):
    with np.load(path, allow_pickle=False) as f:
        data = {k: f[k] for k in ("xr", "xs", "tp", "ts")}
    for k, role in [("xr", "receiver"), ("xs", "source")]:
        data[k] = within(data[k], getattr(contract, role + "_bounds"), role).astype(
            np.float32
        )
    n = len(data["xr"])
    if n < 2 or len(data["xs"]) != n:
        raise ValueError("训练坐标行数必须一致且不少于两行")
    for k in ("tp", "ts"):
        values = np.asarray(data[k], dtype=np.float32)
        if (
            values.shape != (n,)
            or np.any(np.isinf(values))
            or np.any((values < 0) & (values != -12345))
        ):
            raise ValueError("走时必须为非负秒；缺相使用 NaN 或 -12345")
        data[k] = np.where(values == -12345, np.nan, values)
    if np.any(~np.isfinite(data["tp"]) & ~np.isfinite(data["ts"])):
        raise ValueError("每行至少需要 P 或 S 标签")
    return data


def train(args):
    locator, _ = load()
    from bayesloc.training import split_sources, loader, masked_mse, metrics

    device = locator.require_device(args.device)
    contract = ModelContract.model_validate_json(Path(args.contract).read_text())
    if contract.layer_profile:
        raise ValueError("层状走时模型由物理剖面定义，请使用 create-layered")
    data = pairs(args.pairs, contract)
    torch.manual_seed(args.seed)
    if args.validation:
        validation = pairs(args.validation, contract)
        if {tuple(x) for x in data["xs"]} & {tuple(x) for x in validation["xs"]}:
            raise ValueError("独立验证集与训练集存在相同震源坐标")
        train_ids, valid_ids = (
            np.arange(len(data["xr"])),
            np.arange(len(validation["xr"])),
        )
    else:
        train_ids, valid_ids = split_sources(data["xs"], 0.2, args.seed)
        validation = data
    if any(not np.isfinite(data[k][train_ids]).any() for k in ("tp", "ts")):
        raise ValueError("训练集必须覆盖 P 和 S")
    model = make_model(contract, args.hidden_dim).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr)
    output = Path(args.output)
    if output.exists():
        raise ValueError("输出权重已存在，请用新的文件名保存新模型")
    output.parent.mkdir(parents=True, exist_ok=True)
    if not 1 <= args.epochs <= 10000 or args.batch_size < 1 or args.lr <= 0:
        raise ValueError("训练参数无效")
    batches = loader(data, train_ids, args.batch_size, shuffle=True)
    valid = loader(validation, valid_ids, args.batch_size)
    history = []
    best = float("inf")
    for epoch in range(args.epochs):
        model.train()
        for xr, xs, target in batches:
            optimizer.zero_grad(set_to_none=True)
            loss = masked_mse(model(xr.to(device), xs.to(device)), target.to(device))
            if not bool(torch.isfinite(loss)):
                raise ValueError("训练损失非有限")
            loss.backward()
            optimizer.step()
        measured = metrics(model, valid, device)
        history.append({"epoch": epoch + 1, **measured})
        print(json.dumps(history[-1]), flush=True)
        if measured["mse_s2"] < best:
            best = measured["mse_s2"]
            torch.save(
                {
                    "format": "seismicx-travel-time-v1",
                    "architecture": contract.architecture,
                    "contract": contract.model_dump(mode="json"),
                    "hidden_dim": args.hidden_dim,
                    "model_state": {
                        k: v.detach().cpu() for k, v in model.state_dict().items()
                    },
                    "training": {
                        "epoch": epoch + 1,
                        "seed": args.seed,
                        "validation": measured,
                        "pairs_sha256": hashlib.sha256(
                            Path(args.pairs).read_bytes()
                        ).hexdigest(),
                        "validation_sha256": hashlib.sha256(
                            Path(args.validation).read_bytes()
                        ).hexdigest()
                        if args.validation
                        else None,
                        "split": "external_source_disjoint"
                        if args.validation
                        else "distinct_source_coordinates",
                        "loss": "masked P/S MSE; supervised regression",
                    },
                },
                output,
            )
    Path(str(output) + ".history.json").write_text(
        json.dumps(history, indent=2, allow_nan=False)
    )
    np.savez_compressed(
        str(output) + ".split.npz", train_rows=train_ids, validation_rows=valid_ids
    )


def evaluate(args):
    locator, _ = load()
    from bayesloc.training import loader, metrics

    model, contract, _ = load_checkpoint(
        args.checkpoint, locator.require_device(args.device)
    )
    data = pairs(args.pairs, contract)
    report = metrics(
        model,
        loader(data, np.arange(len(data["xr"])), args.batch_size),
        next(model.parameters()).device,
    )
    Path(args.output).write_text(json.dumps(report, indent=2, allow_nan=False))
    print(json.dumps(report))


def convert_upstream(args):
    load()
    from bayesloc.workflow import load_model

    model, geometry = load_model(args.checkpoint, torch.device("cpu"), args.geometry)
    contract = ModelContract(
        coordinate_mode="projected",
        source_bounds=geometry["source_bounds_km"],
        receiver_bounds=geometry["receiver_bounds_km"],
        projection={"kind": "AEQD", "lon0": geometry["lon0"], "lat0": geometry["lat0"]},
        phase_definition=args.phase_definition,
    )
    output = Path(args.output)
    if output.exists():
        raise ValueError("不能覆盖已有模型")
    output.parent.mkdir(parents=True, exist_ok=True)
    torch.save(
        {
            "format": "seismicx-travel-time-v1",
            "architecture": contract.architecture,
            "contract": contract.model_dump(mode="json"),
            "hidden_dim": model.net_merge[0].out_features,
            "model_state": model.state_dict(),
            "training": {
                "converted_upstream_sha256": hashlib.sha256(
                    Path(args.checkpoint).read_bytes()
                ).hexdigest()
            },
        },
        output,
    )
