"""Model coordinates are separate from the sampler's numerically scaled state."""

import math
import numpy as np
from .contract import ModelContract


def within(values, bounds, name):
    values, bounds = np.asarray(values, dtype=float), np.asarray(bounds, dtype=float)
    if values.ndim != 2 or values.shape[1] != 3 or not np.isfinite(values).all():
        raise ValueError(name + " 必须为有限 (N,3) 坐标")
    tolerance = 1e-6  # projection roundtrip precision, not permission to extrapolate
    if np.any(values < bounds[:, 0] - tolerance) or np.any(
        values > bounds[:, 1] + tolerance
    ):
        raise ValueError(name + " 超出走时模型训练范围")
    return values


class Coordinates:
    def __init__(self, contract, geographic_center=None):
        self.contract = ModelContract.model_validate(contract)
        self.forward = self.inverse = None
        if self.contract.coordinate_mode == "projected":
            from pyproj import CRS, Transformer

            p = self.contract.projection
            if p.kind == "AEQD":
                crs = CRS.from_proj4(
                    f"+proj=aeqd +lat_0={p.lat0} +lon_0={p.lon0} +datum=WGS84 +units=m +no_defs"
                )
            else:
                crs = CRS.from_epsg((32700 if p.south else 32600) + p.zone)
            self.forward = Transformer.from_crs(4326, crs, always_xy=True)
            self.inverse = Transformer.from_crs(crs, 4326, always_xy=True)
        # Geographic travel-time networks always see degrees. An affine chart
        # conditions MH proposal sizes in approximate local km without changing
        # the network inputs or introducing another geographic projection model.
        center = (
            np.mean(self.contract.source_bounds, axis=1)
            if geographic_center is None
            else geographic_center
        )
        self.offset = (
            np.array([center[0], center[1], 0.0])
            if self.forward is None
            else np.zeros(3)
        )
        latitude = math.radians(center[1])
        e2 = 6.69437999014e-3
        n = 6378.137 / math.sqrt(1 - e2 * math.sin(latitude) ** 2)
        m = 6378.137 * (1 - e2) / (1 - e2 * math.sin(latitude) ** 2) ** 1.5
        self.scale = (
            np.array([n * math.cos(latitude) * math.pi / 180, m * math.pi / 180, 1.0])
            if self.forward is None
            else np.ones(3)
        )

    def from_geographic(self, values, *, station=False):
        values = np.asarray(values, dtype=float).copy()
        if (
            values.ndim != 2
            or values.shape[1] != 3
            or not np.isfinite(values).all()
            or np.any(np.abs(values[:, 0]) > 180)
            or np.any(np.abs(values[:, 1]) > 90)
        ):
            raise ValueError("需要合法 [经度,纬度,深度km]，经度在前")
        if self.forward:
            p = self.contract.projection
            x, y = self.forward.transform(values[:, 0], values[:, 1], errcheck=True)
            values[:, 0], values[:, 1] = (
                np.asarray(x) / 1000 - p.x_offset_km,
                np.asarray(y) / 1000 - p.y_offset_km,
            )
        return within(
            values,
            self.contract.receiver_bounds if station else self.contract.source_bounds,
            "台站" if station else "震源",
        )

    def to_geographic(self, values):
        values = np.asarray(values, dtype=float).copy()
        if self.inverse:
            p = self.contract.projection
            x, y = self.inverse.transform(
                (values[..., 0] + p.x_offset_km) * 1000,
                (values[..., 1] + p.y_offset_km) * 1000,
                errcheck=True,
            )
            values[..., 0], values[..., 1] = x, y
        if not np.isfinite(values).all():
            raise ValueError("无法反投影定位结果")
        return values

    def to_solver(self, values):
        return (np.asarray(values) - self.offset) * self.scale

    def from_solver(self, values):
        return np.asarray(values) / self.scale + self.offset

    def solver_bounds(self, min_depth, max_depth):
        bounds = self.to_solver(np.asarray(self.contract.source_bounds).T).T
        bounds[2] = [min_depth, max_depth]
        return bounds
