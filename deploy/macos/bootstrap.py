"""Repeatable Apple Silicon setup; preserve existing configuration and catalogues."""

import argparse
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

APP = Path(__file__).resolve().parents[2]


def write_environment(path, root):
    if path.exists():
        print("Existing .env preserved; database settings also remain unchanged.")
        return False
    values = {
        "DATA_DIR": str(root / "runtime"),
        "SKILL_DIR": str(APP / "external/seismicx-catalog"),
        "PLATFORM_NAME": "SeismicX Mac mini",
        "AUTO_SYNC": "true",
        "INFERENCE_BACKEND": "mps",
        "EDGE_ENABLED": "true",
        "EDGE_MAX_STATIONS": "128",
        "EDGE_WINDOW_SECONDS": "300",
        "EDGE_INTERVAL_SECONDS": "60",
        "EDGE_INPUT_DELAY_SECONDS": "20",
        "SEEDLINK_SHARDS": "4",
        "WAVEFORM_RETENTION_HOURS": "6",
        "WAVEFORM_DISK_LIMIT_GB": "10",
        "QUEUE_CAPACITY": "128",
        "LLM_BASE_URL": "http://127.0.0.1:8012/v1",
        "LLM_MODEL": "Qwen3-4B-MLX-4bit",
        "LLM_CONTEXT_TOKENS": "7900",
        "LLM_OUTPUT_TOKENS": "768",
        "BROADCAST_LLM_PROVIDER": "local",
        "BROADCAST_RELAY_URL": "",
        "LLM_API_KEY": "",
        "CLOUD_LLM_BASE_URL": "",
        "CLOUD_LLM_MODEL": "",
        "CLOUD_LLM_API_KEY": "",
    }
    # python-dotenv-compatible quoted strings, including spaces in home directories.
    text = "# Generated for this Mac; do not commit credentials.\n" + "".join(
        "SEISMICX_" + k + "='" + v.replace("\\", "\\\\").replace("'", "\\'") + "'\n"
        for k, v in values.items()
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / "SeismicX")
    parser.add_argument(
        "--start",
        action="store_true",
        help="Install and start seven user LaunchAgents after validation",
    )
    parser.add_argument(
        "--skip-model-download",
        action="store_true",
        help="Require an already downloaded complete model",
    )
    parser.add_argument(
        "--with-bayes-location",
        action="store_true",
        help="Install optional Bayesian locator and projection dependency",
    )
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    if (
        platform.system() != "Darwin"
        or platform.machine() != "arm64"
        or sys.version_info[:2] != (3, 12)
    ):
        parser.error("Use native ARM64 Python 3.12 on an Apple Silicon Mac")
    if APP != root / "app":
        parser.error(
            "Clone the project into ROOT/app first, or choose the matching --root"
        )
    for name in ("git", "npm", "node"):
        if not shutil.which(name):
            parser.error(
                name + " is missing; install prerequisites from the deployment guide"
            )
    node = subprocess.check_output(["node", "--version"], text=True).strip()
    if int(node.lstrip("v").split(".")[0]) < 22:
        parser.error("Node.js 22 or newer is required")
    if shutil.disk_usage(root).free < 12 * 1024**3:
        parser.error(
            "At least 12 GiB free space is required for installation; reserve more for waveform retention"
        )

    def run(*command, **kwargs):
        subprocess.run(list(map(str, command)), cwd=APP, check=True, **kwargs)

    for folder in ("runtime", "models", "logs", "config", "backups"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    for env, requirements in (
        ("venv", "requirements-app.lock.txt"),
        ("mlx-venv", "requirements-mlx.txt"),
    ):
        path = root / env
        if not (path / "bin/python").exists():
            run(sys.executable, "-m", "venv", path)
        run(
            path / "bin/python",
            "-m",
            "pip",
            "install",
            "-r",
            APP / "deploy/macos" / requirements,
        )
    python = root / "venv/bin/python"
    run(python, "scripts/install_algorithms.py")
    if args.with_bayes_location:
        run(python, "-m", "pip", "install", "-r", "requirements-location.txt")
        run(python, "scripts/install_location.py")
    run("npm", "ci")
    run("npm", "run", "build")
    write_environment(APP / ".env", root)
    model = root / "models/Qwen3-4B-MLX-4bit"
    if not args.skip_model_download:
        run(
            root / "mlx-venv/bin/python",
            "-c",
            "from modelscope import snapshot_download; import sys; snapshot_download('Qwen/Qwen3-4B-MLX-4bit', local_dir=sys.argv[1])",
            model,
        )
    for file in ("config.json", "tokenizer.json", "model.safetensors"):
        if not (model / file).is_file():
            raise SystemExit("Incomplete model download: " + file)
    account = subprocess.check_output(
        [
            str(python),
            "-c",
            "from backend.db import init_db,one; from backend.auth import init_auth; init_db(); init_auth(); print(bool(one('SELECT 1 FROM admin_users WHERE enabled=1 LIMIT 1')))",
        ],
        cwd=APP,
        text=True,
    ).strip()
    if account != "True":
        if not sys.stdin.isatty():
            raise SystemExit(
                "Initialize the administrator interactively with venv/bin/python app/scripts/admin_account.py, then rerun"
            )
        run(python, "scripts/admin_account.py")
    run(python, "scripts/doctor.py", "--device")
    if args.start:
        run(python, "deploy/macos/install_launch_agents.py", "--root", root)
    print(
        "Deployment ready. "
        + (
            "Open http://127.0.0.1:5012; wait for model warmup."
            if args.start
            else "Run install_launch_agents.py --root " + str(root) + " to start."
        )
    )


if __name__ == "__main__":
    main()
