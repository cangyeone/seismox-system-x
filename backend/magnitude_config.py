"""ML policy; regional applicability is explicit and independent of the locator."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Magnitude(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    auto_enabled: bool = False
    region: Literal["", "R11", "R12", "R13", "R14", "R15"] = ""
    scope_south: float = Field(0, ge=-90, le=90)
    scope_north: float = Field(0, ge=-90, le=90)
    scope_west: float = Field(0, ge=-180, le=180)
    scope_east: float = Field(0, ge=-180, le=180)
    min_stations: int = Field(2, ge=2, le=32)
    max_stations: int = Field(32, ge=2, le=64)
    max_distance_km: float = Field(600, gt=0, le=1000)
    require_two_horizontals: bool = True
    max_station_deviation: float = Field(1, gt=0, le=5)
    freqmin: float = Field(0.8, gt=0, le=20)
    freqmax: float = Field(10, gt=0, le=100)
    pre_filt_f1: float = Field(0.001, gt=0)
    pre_filt_f2: float = Field(1 / 60, gt=0)
    pre_filt_f3: float = Field(10, gt=0)
    pre_filt_f4: float = Field(20, gt=0)
    response_water_level: float = Field(20, ge=0, le=100)

    @model_validator(mode="after")
    def coherent(self):
        if self.max_stations < self.min_stations:
            raise ValueError("震级最大台站数不能少于最少台站数")
        if (
            not self.pre_filt_f1
            < self.pre_filt_f2
            < self.pre_filt_f3
            < self.pre_filt_f4
        ):
            raise ValueError("响应预滤波四个拐点必须严格递增")
        if not self.freqmin < self.freqmax <= self.pre_filt_f3:
            raise ValueError("震级滤波频率必须递增，且高频不超过响应预滤波第三拐点")
        if self.auto_enabled and (
            not self.region
            or self.scope_south >= self.scope_north
            or self.scope_west >= self.scope_east
        ):
            raise ValueError(
                "启用自动 ML 前须指定区域曲线及有效经纬度范围（暂不支持跨日期线）"
            )
        return self

    def contains(self, event):
        return (
            self.scope_south <= event["latitude"] <= self.scope_north
            and self.scope_west <= event["longitude"] <= self.scope_east
        )
