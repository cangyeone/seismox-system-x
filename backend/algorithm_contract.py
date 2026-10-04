"""Pinned algorithm metadata, usable without importing any execution backend."""

from .config import settings

SKILL_REVISION = "eebb87878ae27fbc8e33214c38c44fdeff9ba07b"
MODEL_SHA256 = "900dbf785d39b16fcaab5f53d04adddf6796b47f7aec17929abc6e7cfa5b2ddb"


def engine_status():
    script = settings.skill_dir / "scripts/seismicx_catalog.py"
    return {
        "installed": script.is_file(),
        "revision": SKILL_REVISION,
        "picker": "PNSN v3 / Pg,Sg,Pn,Sn",
        "association": "SeismicX Python REAL",
        "magnitude": "SeismicX skill · seedtools DD1 · 响应标定 ML / R11–R15",
        "location": "Bayes Location（独立经纬度 / 投影走时模型）或原有 grid",
        "domain": "区域地震 ≤2000 km；均匀速度基线需区域标定",
        "model_sha256": MODEL_SHA256,
        "inference_backend": settings.inference_backend,
        "npu_model_installed": settings.npu_model.is_file(),
    }
