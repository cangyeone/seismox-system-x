"""Fixed-length, dynamic-batch PNSN v3 JIT, including its differential pass.

Reference: cangyeone/pnsn makejit.pnsn.diff.v3.py and jit_picker_base.py.
The wrapper accepts [B, 3, L] raw E/N/Z and returns [B, 5, L]. NMS and the
cross-window lifecycle belong to SlidingStation, outside the model graph.
"""

import hashlib
import json
from pathlib import Path
import os
import time
import torch
from torch import nn
import numpy as np
from ..algorithm_contract import MODEL_SHA256
from ..config import settings
from .npu import npu_lease
from .sliding import WindowSpec

CONTRACT = "pnsn-v3-batch-diff-1"


class BatchV3(nn.Module):
    __constants__ = ["length", "use_diff"]

    def __init__(self, network, length=10240, use_diff=True):
        super().__init__()
        self.model = network
        self.length = length
        self.use_diff = use_diff

    def normalize(self, wave):
        centered = wave - wave.mean(dim=2, keepdim=True)
        return centered / (centered.std(dim=2, keepdim=True, unbiased=True) + 1e-6)

    def forward(self, samples: torch.Tensor) -> torch.Tensor:
        if samples.dim() != 3 or samples.size(1) != 3 or samples.size(2) != self.length:
            raise RuntimeError("PNSN expects [batch, 3, configured_length]")
        # Match the upstream T-2 clamping at the right boundary of a full window.
        raw = torch.cat((samples[:, :, :-1], samples[:, :, -2:-1]), dim=2)
        raw = self.normalize(raw)
        if self.use_diff:
            delta = samples[:, :, 1:] - samples[:, :, :-1]
            delta = self.normalize(torch.cat((delta, delta[:, :, -1:]), dim=2))
            # One model call batches stations AND both v3 hypotheses. There is
            # no Python loop over stations in the network forward path.
            probabilities = self.model(torch.cat((raw, delta), dim=0))
            batch = samples.size(0)
            return torch.maximum(probabilities[:batch], probabilities[batch:])
        return self.model(raw)


def export_model(target, length=10240, use_diff=True):
    WindowSpec(window=length, step=min(1024, length))
    source = settings.skill_dir / "assets/models/pnsn.v3.jit"
    if hashlib.sha256(source.read_bytes()).hexdigest() != MODEL_SHA256:
        raise RuntimeError("PNSN v3 模型校验失败")
    picker = torch.jit.load(str(source), map_location="cpu").eval()
    module = torch.jit.freeze(
        torch.jit.script(BatchV3(picker.model, length, use_diff).eval())
    )
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(f".{os.getpid()}.tmp")
    torch.jit.save(module, str(temporary))
    temporary.replace(target)
    return module


class BatchEngine:
    """Keep one compiled v3 model resident; accept any nonempty batch <= capacity."""

    def __init__(self, *, length=10240, batch=16, use_diff=True, device="cpu"):
        if device not in {"cpu", "mps"}:
            raise ValueError("批量 v3 JIT 需要 CPU 或 Apple Metal 后端")
        if device == "mps" and not torch.backends.mps.is_available():
            raise RuntimeError("Apple Metal unavailable; select torch-cpu explicitly")
        self.sequence, self.batch, self.use_diff = length, batch, use_diff
        self.model_sha256 = MODEL_SHA256
        self.backend = f"PNSN v3 {'diff' if use_diff else 'raw'} batch JIT / {device}"
        self.calls, self.seconds = 0, 0.0
        self.device = device
        torch.set_num_threads(4)
        identity = {
            "contract": CONTRACT,
            "length": length,
            "diff": use_diff,
            "source": MODEL_SHA256,
            "implementation": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        }
        self.path = (
            settings.data_dir
            / "models"
            / f"pnsn-v3-batch-{length}-{'diff' if use_diff else 'raw'}.jit"
        )
        manifest = self.path.with_suffix(".json")
        with npu_lease():
            valid = False
            try:
                stored = json.loads(manifest.read_text())
                valid = (
                    stored["identity"] == identity
                    and stored["sha256"]
                    == hashlib.sha256(self.path.read_bytes()).hexdigest()
                )
            except (OSError, ValueError, KeyError):
                pass
            if not valid:
                export_model(self.path, length, use_diff)
                manifest.write_text(
                    json.dumps(
                        {
                            "identity": identity,
                            "sha256": hashlib.sha256(
                                self.path.read_bytes()
                            ).hexdigest(),
                        }
                    )
                )
            self.model = torch.jit.freeze(
                torch.jit.load(str(self.path), map_location=device).eval()
            )

    def infer(self, data):
        if (
            data.ndim != 3
            or data.shape[1:] != (3, self.sequence)
            or not 1 <= len(data) <= self.batch
            or not np.isfinite(data).all()
        ):
            raise ValueError("批量输入维度或数值错误")
        with npu_lease(), torch.inference_mode():
            start = time.perf_counter()
            output = (
                self.model(
                    torch.from_numpy(np.ascontiguousarray(data, dtype=np.float32)).to(
                        self.device
                    )
                )
                .cpu()
                .numpy()
            )
            self.seconds += time.perf_counter() - start
        self.calls += 1
        if (
            output.shape != (len(data), 5, self.sequence)
            or not np.isfinite(output).all()
        ):
            raise RuntimeError("批量模型输出异常")
        return output
