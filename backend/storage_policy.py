"""Storage policy cache: maintenance never needs a healthy central database."""

import json
import math
import fcntl
import os
from pathlib import Path
import tempfile
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from .config import settings


class StoragePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    local_retention_hours: float = Field(
        default_factory=lambda: settings.waveform_retention_hours
        if settings.edge_enabled
        else settings.waveform_retention_days * 24,
        ge=0,
        le=876000,
    )
    local_max_gb: float = Field(
        default_factory=lambda: settings.waveform_disk_limit_gb, ge=0, le=10000000
    )
    local_reserve_gb: float = Field(2, ge=2, le=100000)
    local_warning_gb: float = Field(5, ge=2, le=100000)
    external_enabled: bool = False
    external_mount: str = Field("", max_length=500)
    external_max_gb: float = Field(0, ge=0, le=10000000)
    external_reserve_gb: float = Field(5, ge=1, le=100000)
    external_warning_gb: float = Field(10, ge=1, le=100000)
    external_full_mode: Literal["ring", "pause"] = "ring"
    backup_enabled: bool = False

    @model_validator(mode="after")
    def coherent(self):
        if not self.local_retention_hours and not self.local_max_gb:
            raise ValueError("本地循环存储至少设置一个期限或容量上限")
        if (
            self.local_warning_gb < self.local_reserve_gb
            or self.external_warning_gb < self.external_reserve_gb
        ):
            raise ValueError("空间告警阈值不能低于保留空间")
        if self.external_enabled:
            p = Path(self.external_mount)
            if (
                not self.external_mount
                or not p.is_absolute()
                or p == Path("/")
                or ".." in p.parts
            ):
                raise ValueError("外部存储必须填写已挂载磁盘的绝对挂载路径")
            if (
                p.resolve() == settings.data_dir.resolve()
                or p.resolve() in settings.data_dir.resolve().parents
            ):
                raise ValueError("外部存储不能指向系统运行目录或其上级")
        return self


def required_picker_history(configuration=None):
    if not settings.edge_enabled or settings.inference_backend == "bm1684x":
        return 0
    config = configuration or {}
    picking, system = config.get("picking", {}), config.get("system", {})
    mode = picking.get("sampling_mode", settings.pick_sampling_mode)
    rate = (
        1
        if mode == "native"
        else picking.get("sample_rate_hz", settings.pick_sample_rate_hz)
    )
    return (
        4 * picking.get("window_samples", settings.pick_window_samples) / rate
        + system.get("edge_max_input_lag_seconds", settings.edge_max_input_lag_seconds)
        + system.get("edge_window_seconds", settings.edge_window_seconds)
        + system.get("edge_interval_seconds", settings.edge_interval_seconds)
        + 60
    )


def picker_history():
    path = settings.data_dir / "storage-policy.json"
    saved = json.loads(path.read_text()) if path.exists() else {}
    value = saved.get("picker_history_seconds", required_picker_history())
    if (
        not isinstance(value, (float, int))
        or not math.isfinite(value)
        or not 0 <= value <= 200000
    ):
        raise ValueError("拾取历史保护缓存无效，拒绝清理波形")
    return value


def _publish(value, revision, configuration=None):
    """Called after a committed configuration change, with atomic local replacement."""
    policy = StoragePolicy.model_validate(value).model_dump()
    target = settings.data_dir / "storage-policy.json"
    if (
        target.exists()
        and json.loads(target.read_text()).get("revision", -1) > revision
    ):
        return
    history = (
        required_picker_history(configuration)
        if configuration is not None
        else picker_history()
    )
    content = json.dumps(
        {"revision": revision, "policy": policy, "picker_history_seconds": history},
        sort_keys=True,
    )
    if target.exists() and target.read_text() == content:
        return
    fd, name = tempfile.mkstemp(prefix=".storage-policy-", dir=settings.data_dir)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, target)
        directory = os.open(settings.data_dir, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def read():
    path = settings.data_dir / "storage-policy.json"
    if not path.exists():
        return StoragePolicy()
    # An invalid policy must not silently enable deletion using unrelated defaults.
    return StoragePolicy.model_validate(json.loads(path.read_text())["policy"])


def publish(value, revision, *, configuration=None):
    with (settings.data_dir / "storage-policy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            _publish(value, revision, configuration)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
