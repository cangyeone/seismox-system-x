"""Science settings are data contracts; importing them never loads a model."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class ScienceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    refinement_enabled: bool = False
    refinement_method: Literal["aic", "cnn"] = "aic"
    refinement_model_id: str = Field("", max_length=80, pattern=r"^[A-Za-z0-9_-]*$")
    refinement_apply: bool = False
    refinement_max_shift_s: float = Field(0.5, ge=0.02, le=2)
    refinement_min_snr: float = Field(3, ge=1, le=100)
    quality_min_stations: int = Field(3, ge=3, le=32)
    quality_min_picks: int = Field(5, ge=4, le=64)
    quality_max_rms_s: float = Field(1, gt=0, le=10)
    quality_max_azimuth_gap: float = Field(180, ge=90, le=360)
    classification_model_id: str = Field("", max_length=80, pattern=r"^[A-Za-z0-9_-]*$")
    classification_min_probability: float = Field(0.8, ge=0.5, le=1)


EVENT_TYPES = ("unknown", "earthquake", "blast", "noise", "landslide", "other")
