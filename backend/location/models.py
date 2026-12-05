"""Travel-time models with independent geographic and projected contracts."""

import io
import numpy as np
import torch
from torch import nn
from .contract import ModelContract
from .coordinates import within
from .upstream import load


class GeographicTravelTimeNet(nn.Module):
    def __init__(self, contract, hidden_dim=128):
        super().__init__()
        contract = ModelContract.model_validate(contract)
        if contract.coordinate_mode != "geographic":
            raise ValueError("经纬度网络需要独立的经纬度契约")
        bounds = np.concatenate([contract.receiver_bounds, contract.source_bounds])
        center = bounds.mean(axis=1)
        scale = np.maximum((bounds[:, 1] - bounds[:, 0]) / 2, 1e-3)
        # Buffers are derived from the immutable contract, never accepted from weights.
        self.register_buffer(
            "center", torch.tensor(center, dtype=torch.float32), persistent=False
        )
        self.register_buffer(
            "scale", torch.tensor(scale, dtype=torch.float32), persistent=False
        )
        layers = [nn.Linear(6, hidden_dim), nn.Tanh()]
        for _ in range(6):
            layers.extend([nn.Linear(hidden_dim, hidden_dim), nn.Tanh()])
        layers.extend([nn.Linear(hidden_dim, 2), nn.Softplus()])
        self.net_geographic = nn.Sequential(*layers)

    def forward(self, receiver, source):
        return (
            self.net_geographic(
                (torch.cat([receiver, source], dim=-1) - self.center) / self.scale
            )
            * 10
        )


def make_model(contract, hidden_dim):
    contract = ModelContract.model_validate(contract)
    if contract.layer_profile:
        from .layered import LayeredTravelTime

        return LayeredTravelTime(contract.coordinate_mode)
    if not 4 <= hidden_dim <= 1024:
        raise ValueError("模型宽度须在 4–1024 内")
    return (
        GeographicTravelTimeNet(contract, hidden_dim)
        if contract.coordinate_mode == "geographic"
        else load()[0].TravelTimeNet(hidden_dim)
    )


def load_checkpoint(source, device="cpu"):
    payload = torch.load(
        io.BytesIO(source) if isinstance(source, bytes) else source,
        map_location="cpu",
        weights_only=True,
    )
    contract = ModelContract.model_validate(payload["contract"])
    if (
        payload.get("format") != "seismicx-travel-time-v1"
        or payload.get("architecture") != contract.architecture
    ):
        raise ValueError("不兼容的走时模型；经纬度权重和投影权重不能互换")
    model = make_model(
        contract, 0 if contract.layer_profile else int(payload["hidden_dim"])
    )
    model.load_state_dict(payload["model_state"], strict=True)
    if any(not bool(torch.isfinite(p).all()) for p in model.parameters()):
        raise ValueError("模型包含非有限权重")
    return model.to(device).eval(), contract, payload


def predict(model, contract, receiver, source):
    receiver = within(receiver, contract.receiver_bounds, "台站")
    source = within(source, contract.source_bounds, "震源")
    if receiver.shape != source.shape:
        raise ValueError("台站/震源坐标行数必须一致")
    device = next(model.parameters()).device
    with torch.no_grad():
        xr = torch.as_tensor(receiver, dtype=torch.float32, device=device)
        xs = torch.as_tensor(source, dtype=torch.float32, device=device)
        if contract.layer_profile:
            from .layered import MAX_DISTANCE_KM

            if bool((model.horizontal_distance(xr, xs) > MAX_DISTANCE_KM).any()):
                raise ValueError("层状走时的震中距须在 600 km 以内")
        output = model(xr, xs).cpu().numpy()
    if (
        output.shape != (len(receiver), 2)
        or not np.isfinite(output).all()
        or np.any(output < 0)
    ):
        raise ValueError("模型未输出有效的 P/S 走时")
    return output


class SamplerModel(nn.Module):
    def __init__(self, model, coordinates):
        super().__init__()
        self.model = model
        self.register_buffer(
            "offset", torch.tensor(coordinates.offset, dtype=torch.float32)
        )
        self.register_buffer(
            "scale", torch.tensor(coordinates.scale, dtype=torch.float32)
        )

    def forward(self, receiver, source):
        return self.model(
            receiver / self.scale + self.offset, source / self.scale + self.offset
        )
