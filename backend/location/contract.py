"""Lightweight model contracts; safe to import in API processes without PyTorch."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Projection(Strict):
    kind: Literal["AEQD", "UTM"] = "AEQD"
    lon0: float = Field(0, ge=-180, le=180)
    lat0: float = Field(0, gt=-90, lt=90)
    zone: int = Field(31, ge=1, le=60)
    south: bool = False
    x_offset_km: float = 0
    y_offset_km: float = 0

    def canonical(self):
        base = {
            "kind": self.kind,
            "x_offset_km": self.x_offset_km,
            "y_offset_km": self.y_offset_km,
        }
        return {
            **base,
            **(
                {"lon0": self.lon0, "lat0": self.lat0}
                if self.kind == "AEQD"
                else {"zone": self.zone, "south": self.south}
            ),
        }


class ModelContract(Strict):
    schema_version: Literal[1] = 1
    coordinate_mode: Literal["geographic", "projected"]
    source_bounds: list[tuple[float, float]] = Field(min_length=3, max_length=3)
    receiver_bounds: list[tuple[float, float]] = Field(min_length=3, max_length=3)
    projection: Projection | None = None
    depth_datum: Literal["mean_sea_level"] = "mean_sea_level"
    phase_definition: Literal["first_arrival", "unspecified"] = "unspecified"
    layer_profile: Literal["iasp91-crust-mantle-v1"] | None = None

    @model_validator(mode="after")
    def coherent(self):
        for name in ("source_bounds", "receiver_bounds"):
            bounds = getattr(self, name)
            if any(a > b or (name == "source_bounds" and a == b) for a, b in bounds):
                raise ValueError("坐标范围必须递增，震源范围每个轴须有非零宽度")
            if self.coordinate_mode == "geographic":
                if not (
                    -180 <= bounds[0][0] < bounds[0][1] <= 180
                    and -89 < bounds[1][0] < bounds[1][1] < 89
                ):
                    raise ValueError(
                        "经纬度模型要求经度在 ±180、纬度在 ±89 度内；跨日期线请分区"
                    )
                if not self.layer_profile and any(b - a > 60 for a, b in bounds[:2]):
                    raise ValueError("单个经纬度模型限区域范围，每个水平轴不超过 60 度")
            if bounds[2][0] < -20 or bounds[2][1] > 800:
                raise ValueError("深度范围须在 -20 至 800 km 内，正值向下")
        if (self.projection is not None) != (self.coordinate_mode == "projected"):
            raise ValueError("投影模型必须绑定投影参数；经纬度模型不能携带投影配置")
        if self.layer_profile and (
            self.phase_definition != "first_arrival"
            or self.source_bounds[2][0] < 0
            or self.source_bounds[2][1] > 70
            or self.receiver_bounds[2][1] > 20
        ):
            raise ValueError("层状走时仅支持 P/S 首波、0–70 km 震源和浅层台站")
        return self

    @property
    def architecture(self):
        if self.layer_profile:
            return f"seismicx-layered-{self.coordinate_mode}-v1"
        return (
            "bayesloc-projected-v1"
            if self.coordinate_mode == "projected"
            else "seismicx-geographic-v1"
        )

    @property
    def units(self):
        return (
            ["deg", "deg", "km"]
            if self.coordinate_mode == "geographic"
            else ["km", "km", "km"]
        )


def projection_from_settings(values):
    return Projection(**{k: values["projection_" + k] for k in Projection.model_fields})


def validate_selection(values, model):
    contract = ModelContract.model_validate(model["contract"])
    if values["coordinate_mode"] != contract.coordinate_mode:
        raise ValueError("所选走时模型的坐标类型不匹配")
    if (
        contract.projection
        and projection_from_settings(values).canonical()
        != contract.projection.canonical()
    ):
        raise ValueError(
            "投影参数与模型训练契约不同，请选择匹配模型；不能只修改投影参数复用旧权重"
        )
    if (
        values["phase_policy"] == "first_arrival"
        and contract.phase_definition != "first_arrival"
    ):
        raise ValueError("只有声明为 P/S 首波的模型可以合并 Pg/Pn、Sg/Sn")
    if (
        values["min_depth"] < contract.source_bounds[2][0]
        or values["max_depth"] > contract.source_bounds[2][1]
    ):
        raise ValueError("定位深度范围超过走时模型的训练范围")
    return contract
