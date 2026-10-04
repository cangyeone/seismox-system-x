"""Install per-user, supervised SeismicX services on an Apple Silicon Mac."""

import argparse
import os
from pathlib import Path
import plistlib
import subprocess


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--services", nargs="+", default=["api", "worker", "collector", "edge", "model", "tunnel"])
    args = parser.parse_args()
    root = args.root.resolve()
    python = str(root / "venv/bin/python")
    commands = {
        "api": [python, "-m", "uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "5012", "--no-access-log"],
        "worker": [python, "-m", "backend.worker"],
        "collector": [python, "-m", "backend.collector", "--mode", "seedlink"],
        "edge": [python, "-m", "backend.edge.realtime"],
        "model": [str(root / "mlx-venv/bin/python"), "-m", "mlx_lm", "server", "--model", "Qwen3-4B-MLX-4bit", "--host", "127.0.0.1", "--port", "8012", "--chat-template-args", '{"enable_thinking":false}', "--decode-concurrency", "1", "--prompt-concurrency", "1", "--prefill-step-size", "512", "--prompt-cache-size", "2", "--prompt-cache-bytes", "536870912", "--max-tokens", "768"],
        "tunnel": ["/opt/homebrew/bin/frpc", "-c", str(root / "config/frpc.toml")],
    }
    agents = Path.home() / "Library/LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    for service in args.services:
        label = f"org.seismicx.{service}"
        path = agents / f"{label}.plist"
        config = {
            "Label": label,
            "ProgramArguments": commands[service],
            "WorkingDirectory": str(root / ("models" if service == "model" else "app")),
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 10,
            "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin", "PYTHONUNBUFFERED": "1", "OMP_NUM_THREADS": "4", "OPENBLAS_NUM_THREADS": "2", "NUMBA_NUM_THREADS": "4", "NO_PROXY": "127.0.0.1,localhost,::1"},
            "SoftResourceLimits": {"NumberOfFiles": 16384},
            "StandardOutPath": str(root / "logs" / f"{service}.log"),
            "StandardErrorPath": str(root / "logs" / f"{service}.log"),
        }
        subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True)
        with path.open("wb") as handle:
            plistlib.dump(config, handle)
        subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
        print(f"Started {label}")


if __name__ == "__main__":
    main()
