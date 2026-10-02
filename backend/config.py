from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SEISMICX_", env_file=ROOT / ".env", extra="ignore"
    )
    data_dir: Path = ROOT / "runtime"
    skill_dir: Path = ROOT / "external/seismicx-catalog"
    auto_sync: bool = True
    sync_seconds: int = 120
    api_token: str = ""
    llm_base_url: str = "http://localhost:11434/v1"
    llm_model: str = "qwen3:4b"
    llm_api_key: str = ""
    llm_context_tokens: int = 7900
    llm_output_tokens: int = 1400
    seedlink_server: str = "geofon.gfz.de:18000"
    queue_capacity: int = 128
    waveform_retention_days: int = 7
    waveform_disk_limit_gb: float = 10


settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
