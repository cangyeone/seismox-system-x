"""Run the pinned PNSN dense network on Apple Metal or an explicit CPU backend."""

import hashlib
import time
import numpy as np
from ..config import settings
from .npu import SEQUENCE, npu_lease


class TorchEngine:
    def __init__(self, device="mps", batch=8):
        import torch
        from ..algorithm_contract import MODEL_SHA256

        if device not in {"cpu", "mps"}:
            raise ValueError("PNSN Torch device must be cpu or mps")
        if device == "mps" and not torch.backends.mps.is_available():
            raise RuntimeError("Apple Metal unavailable; select torch-cpu explicitly")
        path = settings.skill_dir / "assets/models/pnsn.v3.jit"
        self.model_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        if self.model_sha256 != MODEL_SHA256:
            raise RuntimeError("PNSN 模型校验失败")
        torch.set_num_threads(4)
        with npu_lease():
            picker = torch.jit.load(str(path), map_location="cpu").eval()
            network = picker.model if hasattr(picker, "model") else picker
            self.model = torch.jit.freeze(network.to(device))
        self.device = device
        self.batch = batch
        self.calls = 0
        self.seconds = 0.0
        self.backend = "Apple Metal FP32" if device == "mps" else "PyTorch CPU FP32"

    def infer(self, data):
        import torch

        if data.shape != (self.batch, 3, SEQUENCE):
            raise ValueError("PNSN input must match the configured batch")
        with npu_lease(), torch.inference_mode():
            started = time.perf_counter()
            tensor = torch.from_numpy(np.ascontiguousarray(data, dtype=np.float32))
            output = self.model(tensor.to(self.device)).cpu().numpy()
            self.seconds += time.perf_counter() - started
        self.calls += 1
        if output.shape != (self.batch, 5, SEQUENCE) or not np.isfinite(output).all():
            raise RuntimeError("PNSN returned invalid probabilities")
        return output
