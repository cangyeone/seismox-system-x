"""Deployment diagnostics. Never prints credentials or changes runtime settings."""

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def inspect(args):
    from backend.config import settings
    from backend.algorithm_contract import MODEL_SHA256

    checks = []

    def check(name, ok, detail, required=True):
        checks.append(
            {"name": name, "ok": bool(ok), "required": required, "detail": detail}
        )

    check("python", sys.version_info[:2] == (3, 12), sys.version.split()[0])
    check("frontend", (ROOT / "dist/index.html").is_file(), "npm ci && npm run build")
    path = settings.skill_dir / "assets/models/pnsn.v3.jit"
    check(
        "pnsn",
        path.is_file()
        and hashlib.sha256(path.read_bytes()).hexdigest() == MODEL_SHA256,
        "pinned skill / SHA-256",
    )
    dbpath = (settings.data_dir / "seismicx.sqlite3").resolve()
    try:
        with sqlite3.connect(dbpath.as_uri() + "?mode=ro", uri=True, timeout=5) as db:
            check(
                "database",
                db.execute("PRAGMA quick_check").fetchone()[0] == "ok",
                "SQLite quick_check",
            )
            check(
                "administrator",
                bool(db.execute("SELECT 1 FROM admin_account LIMIT 1").fetchone()),
                "scripts/admin_account.py",
            )
    except sqlite3.Error as exc:
        check(
            "database",
            False,
            type(exc).__name__ + ": initialize with scripts/admin_account.py",
        )
    free = shutil.disk_usage(settings.data_dir).free / 1024**3
    check(
        "disk",
        free >= 2,
        f"{free:.1f} GiB free; waveform limit {settings.waveform_disk_limit_gb:g} GiB",
    )
    if args.services:
        try:
            from backend.health import snapshot

            status = snapshot()
            check("services", status["status"] == "ok", status)
        except Exception as exc:
            check("services", False, type(exc).__name__)
    if args.device:
        import torch

        check(
            "inference",
            not settings.edge_enabled
            or settings.inference_backend in {"mps", "torch-cpu", "bm1684x"},
            settings.inference_backend,
        )
        if settings.inference_backend == "mps":
            check(
                "metal",
                torch.backends.mps.is_available(),
                "torch.backends.mps.is_available",
            )
    if args.url or args.model:
        import httpx

        with httpx.Client(timeout=10, trust_env=False) as client:
            for name, url in (
                ("api", args.url.rstrip("/") + "/api/ready" if args.url else None),
                (
                    "model",
                    settings.llm_base_url.rstrip("/") + "/models"
                    if args.model
                    else None,
                ),
            ):
                if not url:
                    continue
                try:
                    headers = (
                        {"Authorization": "Bearer " + settings.llm_api_key}
                        if name == "model" and settings.llm_api_key
                        else {}
                    )
                    r = client.get(url, headers=headers)
                    r.raise_for_status()
                    value = r.json()
                    check(
                        name,
                        value.get("status") == "ready"
                        if name == "api"
                        else bool(value.get("data")),
                        "HTTP " + str(r.status_code),
                    )
                except Exception as exc:
                    check(name, False, type(exc).__name__)
    return {"ok": all(c["ok"] for c in checks if c["required"]), "checks": checks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--services", action="store_true", help="Require fresh local service heartbeats"
    )
    parser.add_argument(
        "--device", action="store_true", help="Check configured accelerator"
    )
    parser.add_argument(
        "--url", default="", help="Check API readiness, e.g. http://127.0.0.1:5012"
    )
    parser.add_argument(
        "--model",
        action="store_true",
        help="Check configured local model /models endpoint",
    )
    args = parser.parse_args()
    result = inspect(args)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for c in result["checks"]:
            print(
                ("PASS" if c["ok"] else "FAIL")
                + " "
                + c["name"]
                + ": "
                + str(c["detail"])
            )
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
