"""Offline, event-separated training. New models remain candidates until approval."""

import hashlib
import io
import json
import numpy as np
from ..db import connect, one, now
from ..job_leases import fence, workdir
from ..storage_refs import read_bytes, put_bytes
from .features import normalize, RATE, SAMPLES, FEATURES


def split_events(samples):
    ids = sorted(
        {s["event_id"] for s in samples},
        key=lambda x: hashlib.sha256(x.encode()).hexdigest(),
    )
    if len(ids) < 8:
        raise ValueError(
            "训练至少需要 8 个不同的已复核事件，按事件划分训练与独立验证集"
        )
    holdout = set(ids[: max(2, len(ids) // 4)])
    train = np.array([i for i, s in enumerate(samples) if s["event_id"] not in holdout])
    test = np.array([i for i, s in enumerate(samples) if s["event_id"] in holdout])
    return train, test, holdout


def train_refinement(dataset, epochs, progress):
    import torch
    from .models import network
    from .refinement import aic_index

    torch.set_num_threads(2)
    torch.manual_seed(93017)
    arrays = np.load(io.BytesIO(read_bytes(dataset["arrays"])), allow_pickle=False)
    waves, targets = arrays["waves"], arrays["targets"]
    if (
        waves.shape != (len(dataset["samples"]), 3, SAMPLES)
        or not np.isfinite(waves).all()
    ):
        raise ValueError("Invalid training arrays")
    train, test, holdout = split_events(dataset["samples"])
    x = torch.from_numpy(normalize(waves))
    indices = torch.arange(SAMPLES)[None]
    y = torch.exp(-0.5 * ((indices - torch.from_numpy(targets)[:, None]) / 3) ** 2)
    model = network()
    optim = torch.optim.Adam(model.parameters(), lr=0.001)
    loss_fn = torch.nn.BCEWithLogitsLoss(pos_weight=torch.tensor(20.0))
    for epoch in range(epochs):
        progress(f"精修训练 {epoch + 1}/{epochs}")
        for start in range(0, len(train), 32):
            subset = train[start : start + 32]
            optim.zero_grad()
            loss = loss_fn(model(x[subset]), y[subset])
            loss.backward()
            optim.step()
    model.eval()
    with torch.inference_mode():
        predictions = model(x[test]).numpy()
    lo, hi = SAMPLES // 2 - 50, SAMPLES // 2 + 51
    predicted = np.argmax(predictions[:, lo:hi], axis=1) + lo
    error = np.abs(predicted - targets[test]) / RATE
    baseline = np.array(
        [
            abs(aic_index(waves[i], dataset["samples"][i]["phase"], 0.5) - targets[i])
            / RATE
            for i in test
        ]
    )
    metrics = {
        "mae_s": float(error.mean()),
        "p95_s": float(np.quantile(error, 0.95)),
        "baseline_aic_mae_s": float(baseline.mean()),
        "validation_samples": len(test),
        "validation_events": len(holdout),
        "train_events": len({dataset["samples"][i]["event_id"] for i in train}),
    }
    metrics["approval_eligible"] = (
        metrics["mae_s"] <= metrics["baseline_aic_mae_s"] and metrics["p95_s"] <= 0.2
    )
    output = io.BytesIO()
    torch.save(model.state_dict(), output)
    return output.getvalue(), metrics, {"architecture": "onset-cnn-v1", "labels": []}


def train_classification(dataset, epochs, progress):
    samples = dataset["classification"]
    labels = sorted({s["label"] for s in samples})
    if len(labels) < 2 or any(
        sum(s["label"] == label for s in samples) < 6 for label in labels
    ):
        raise ValueError("事件分类至少需要两类，每类至少 6 个已复核并人工分类的事件")
    # Per-class event holdout; never split arrivals of one event across subsets.
    train = []
    test = []
    for label in labels:
        group = sorted(
            [i for i, s in enumerate(samples) if s["label"] == label],
            key=lambda i: hashlib.sha256(samples[i]["event_id"].encode()).hexdigest(),
        )
        n = max(2, len(group) // 4)
        test.extend(group[:n])
        train.extend(group[n:])
    x = np.asarray([s["features"] for s in samples], np.float64)
    y = np.asarray([labels.index(s["label"]) for s in samples])
    if x.shape != (len(samples), len(FEATURES)) or not np.isfinite(x).all():
        raise ValueError("Invalid classification features")
    mean = x[train].mean(axis=0)
    std = np.maximum(x[train].std(axis=0), 1e-6)
    x = (x - mean) / std
    weights = np.zeros((len(FEATURES), len(labels)))
    bias = np.zeros(len(labels))
    for epoch in range(epochs * 20):
        if epoch % 20 == 0:
            progress(f"分类训练 {epoch // 20 + 1}/{epochs}")
        scores = x[train] @ weights + bias
        scores -= scores.max(axis=1, keepdims=True)
        probs = np.exp(scores)
        probs /= probs.sum(axis=1, keepdims=True)
        target = np.eye(len(labels))[y[train]]
        delta = (probs - target) / len(train)
        weights -= 0.05 * (x[train].T @ delta + 0.001 * weights)
        bias -= 0.05 * delta.sum(axis=0)
    predicted = (x[test] @ weights + bias).argmax(axis=1)
    f1 = []
    for i in range(len(labels)):
        tp = np.sum((predicted == i) & (y[test] == i))
        fp = np.sum((predicted == i) & (y[test] != i))
        fn = np.sum((predicted != i) & (y[test] == i))
        f1.append(float(2 * tp / max(1, 2 * tp + fp + fn)))
    metrics = {
        "macro_f1": float(np.mean(f1)),
        "accuracy": float(np.mean(predicted == y[test])),
        "validation_events": len(test),
        "train_events": len(train),
        "approval_eligible": float(np.mean(f1)) >= 0.75,
    }
    artifact = {
        "mean": mean.tolist(),
        "std": std.tolist(),
        "weights": weights.tolist(),
        "bias": bias.tolist(),
    }
    return (
        json.dumps(artifact).encode(),
        metrics,
        {"architecture": "waveform-softmax-v1", "labels": labels},
    )


def run(job_id, data, progress):
    row = one("SELECT * FROM training_datasets WHERE id=?", (data["dataset_id"],))
    if not row:
        raise ValueError("训练数据集不存在")
    dataset = json.loads(read_bytes(row["manifest"]))
    if dataset.get("contract") != {"rate": RATE, "samples": SAMPLES, "version": 1}:
        raise ValueError("Dataset contract mismatch")
    target = data["target"]
    artifact, metrics, extra = {
        "refinement": train_refinement,
        "classification": train_classification,
    }[target](dataset, data["epochs"], progress)
    reference = put_bytes(artifact)
    model_id = "model-" + hashlib.sha256((reference + target).encode()).hexdigest()[:20]
    manifest = {
        "dataset_id": row["id"],
        "dataset_manifest": row["manifest"],
        "target": target,
        "metrics": metrics,
        "contract": {
            "rate": RATE,
            "samples": SAMPLES,
            "features": list(FEATURES),
            "version": 1,
        },
        **extra,
    }
    work = workdir(job_id)
    work.mkdir(parents=True, exist_ok=True)
    (work / "model.json").write_text(json.dumps(manifest, ensure_ascii=False))
    with connect() as con:
        fence(con)
        con.execute(
            "INSERT INTO science_models VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            (model_id, target, reference, json.dumps(manifest), "candidate", now()),
        )
    return {"id": model_id, "status": "candidate", "metrics": metrics}
