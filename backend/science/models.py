"""Immutable model registry with explicit approval and preprocessing contracts."""

import io
import json
import numpy as np
from ..db import one, rows
from ..storage_refs import read_bytes
from .features import RATE, SAMPLES, FEATURES


def listing():
    result = []
    for row in rows(
        "SELECT id,target,status,manifest,created_at FROM science_models ORDER BY created_at DESC LIMIT 100"
    ):
        result.append({**row, "manifest": json.loads(row["manifest"])})
    return result


def resolve(model_id, target, approved=True):
    row = one("SELECT * FROM science_models WHERE id=?", (model_id,))
    if not row or row["target"] != target or (approved and row["status"] != "approved"):
        raise ValueError("需选择已批准且类型匹配的科学模型")
    meta = json.loads(row["manifest"])
    if meta.get("contract") != {
        "rate": RATE,
        "samples": SAMPLES,
        "features": list(FEATURES),
        "version": 1,
    }:
        raise ValueError("Model preprocessing contract mismatch")
    return row, meta


def validate_selection(policy):
    if policy["refinement_method"] == "cnn":
        resolve(policy["refinement_model_id"], "refinement")
    if policy["classification_model_id"]:
        resolve(policy["classification_model_id"], "classification")


def network():
    import torch

    return torch.nn.Sequential(
        torch.nn.Conv1d(3, 16, 9, padding=4),
        torch.nn.ReLU(),
        torch.nn.Conv1d(16, 16, 9, padding=4),
        torch.nn.ReLU(),
        torch.nn.Conv1d(16, 1, 1),
        torch.nn.Flatten(1),
    )


def load_refiner(model_id):
    import torch

    row, _ = resolve(model_id, "refinement")
    model = network()
    model.load_state_dict(
        torch.load(
            io.BytesIO(read_bytes(row["artifact"])),
            map_location="cpu",
            weights_only=True,
        )
    )
    return model.eval()


def classify(model_id, values, threshold):
    row, meta = resolve(model_id, "classification")
    if values is None:
        return {"label": "unknown", "source": "missing_waveforms", "probability": None}
    artifact = json.loads(read_bytes(row["artifact"]))
    x = (np.asarray(values) - np.asarray(artifact["mean"])) / np.asarray(
        artifact["std"]
    )
    logits = x @ np.asarray(artifact["weights"]) + np.asarray(artifact["bias"])
    probabilities = np.exp(logits - logits.max())
    probabilities /= probabilities.sum()
    i = int(probabilities.argmax())
    score = float(probabilities[i])
    return {
        "label": meta["labels"][i] if score >= threshold else "unknown",
        "suggested_label": meta["labels"][i],
        "source": "model",
        "model_id": model_id,
        "probability": score,
    }
