from pathlib import Path
from typing import Literal
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SEISMICX_", env_file=ROOT / ".env", extra="ignore"
    )
    data_dir: Path = ROOT / "runtime"
    hot_waveform_enabled: bool = False
    hot_waveform_samples: int = Field(default=32768, ge=1024, le=131072)
    hot_waveform_max_mb: int = Field(default=256, ge=1, le=4096)
    nats_replicas: int = Field(default=1, ge=1, le=3)
    skill_dir: Path = ROOT / "external/seismicx-catalog"
    bayes_location_dir: Path = ROOT / "external/bayes_location"
    database_url: str = ""  # Secret DSN; never returned by APIs.
    database_pool_size: int = Field(default=4, ge=1, le=16)
    capture_spool: bool = False
    backfill_enabled: bool = False
    backfill_delay_seconds: int = Field(default=180, ge=30, le=3600)
    backfill_lookback_hours: int = Field(default=6, ge=1, le=168)
    backfill_window_seconds: int = Field(default=300, ge=10, le=600)
    backfill_queue_capacity: int = Field(default=20000, ge=10, le=200000)
    backfill_max_attempts: int = Field(default=8, ge=1, le=20)
    backfill_request_interval_seconds: float = Field(default=2, ge=1, le=60)
    queue_backend: Literal["auto", "local", "jetstream"] = "auto"
    node_id: str = "primary"
    object_backend: Literal["local", "s3"] = "local"
    object_root: Path | None = None
    object_bucket: str = ""
    object_endpoint: str = ""
    object_region: str = "us-east-1"
    worker_id: str = ""
    worker_lease_seconds: int = Field(default=90, ge=30, le=600)
    worker_max_attempts: int = Field(default=3, ge=1, le=10)
    nats_url: str = ""  # Server-side URL; token supplied separately.
    nats_token: str = ""
    metrics_port: int = Field(default=9108, ge=1024, le=65535)
    prometheus_url: str = "http://127.0.0.1:9090"
    alertmanager_url: str = "http://127.0.0.1:9093"
    auto_sync: bool = True
    sync_seconds: int = 120
    catalog_poll_seconds: int = 30
    broadcast_ai_interval_seconds: int = 60
    broadcast_relay_url: str = ""
    model_relay_key: str = (
        ""  # Server-only credential; never part of public/admin config.
    )
    broadcast_llm_provider: Literal["local", "cloud"] = "cloud"
    api_token: str = ""  # Deprecated, deliberately grants no access.
    backoffice_owner_id: str = ""  # Optional stable ID for a single-owner deployment.
    zhihu_review_app_id: str = ""
    zhihu_review_app_key: SecretStr = SecretStr("")
    zhihu_review_redirect_uri: str = ""
    llm_base_url: str = "http://localhost:11434/v1"
    llm_model: str = "qwen3:4b"
    llm_api_key: str = ""
    llm_context_tokens: int = 7900
    llm_output_tokens: int = 1400
    activity_llm_api_key: SecretStr = SecretStr("")
    activity_llm_output_tokens: int = Field(default=12000, ge=1000, le=393216)
    deepseek_api_key: SecretStr = SecretStr("")
    literature_base_url: str = ""
    seedlink_server: str = "geofon.gfz.de:18000"
    seedlink_shards: int = 1
    service_base_port: int = Field(default=5013, ge=1024, le=65532)
    collector_shard_timeout_seconds: int = Field(default=60, ge=20, le=3600)
    collector_reconnect_max_seconds: int = Field(default=15, ge=1, le=60)
    edge_cycle_timeout_seconds: int = Field(default=180, ge=30, le=3600)
    queue_capacity: int = 128
    waveform_retention_days: int = 7
    waveform_disk_limit_gb: float = 10
    platform_name: str = "观澜"
    inference_backend: str = "cpu"
    npu_model: Path = ROOT / "runtime/models/pnsn_b8_f16.bmodel"
    npu_library: Path = ROOT / "runtime/models/libseismicx_npu.so"
    pick_window_samples: int = 10240
    pick_step_samples: int = 1024
    pick_min_gap_samples: int = 300
    pick_batch_size: int = 16
    pick_use_diff: bool = True
    pick_sampling_mode: Literal["resample", "native"] = "resample"
    pick_sample_rate_hz: float = 100.0
    pick_poll_seconds: float = 1
    pick_max_windows_per_station: int = 4
    stream_cluster_enabled: bool = False
    stream_partitions: int = Field(default=256, ge=16, le=1024)
    stream_station_capacity: int = Field(default=0, ge=0, le=8192)
    stream_node_weight: float = Field(default=1, ge=0.1, le=100)
    stream_lease_seconds: int = Field(default=60, ge=20, le=300)
    association_slices_per_tick: int = Field(default=32, ge=1, le=256)
    edge_enabled: bool = False
    edge_interval_seconds: int = 60
    edge_window_seconds: int = 180
    edge_max_input_lag_seconds: int = 180
    edge_max_stations: int = 128
    edge_input_delay_seconds: int = 20
    edge_run_retention_hours: float = 12
    waveform_retention_hours: float = 24
    cloud_llm_base_url: str = ""
    cloud_llm_model: str = ""
    cloud_llm_api_key: str = ""


settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
