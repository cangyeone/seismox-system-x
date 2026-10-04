"""Install independent supervised services for the current logged-in Mac user."""

import argparse
import os
from pathlib import Path
import plistlib
import subprocess

SERVICES = (
    "api",
    "worker",
    "collector",
    "edge",
    "feeds",
    "enrichment",
    "model",
    "tunnel",
)


def commands(root, host="0.0.0.0", port=5012):
    python = str(root / "venv/bin/python")
    return {
        "api": [
            python,
            "-m",
            "uvicorn",
            "backend.app:app",
            "--host",
            host,
            "--port",
            str(port),
            "--no-access-log",
        ],
        **{
            name: [python, "-m", "backend." + name]
            for name in ("worker", "feeds", "enrichment")
        },
        "collector": [python, "-m", "backend.collector", "--mode", "seedlink"],
        "edge": [python, "-m", "backend.edge.realtime"],
        "model": [
            str(root / "mlx-venv/bin/python"),
            "-m",
            "mlx_lm",
            "server",
            "--model",
            "Qwen3-4B-MLX-4bit",
            "--host",
            "127.0.0.1",
            "--port",
            "8012",
            "--chat-template-args",
            '{"enable_thinking":false}',
            "--decode-concurrency",
            "1",
            "--prompt-concurrency",
            "1",
            "--prefill-step-size",
            "512",
            "--prompt-cache-size",
            "2",
            "--prompt-cache-bytes",
            "536870912",
            "--max-tokens",
            "768",
        ],
        "tunnel": ["/opt/homebrew/bin/frpc", "-c", str(root / "config/frpc.toml")],
    }


def validate(root, selected, specs):
    required = [
        root / "app/.env",
        root / "app/dist/index.html",
        root / "venv/bin/python",
    ]
    if "model" in selected:
        required += [
            root / "mlx-venv/bin/python",
            root / "models/Qwen3-4B-MLX-4bit/config.json",
        ]
    if "tunnel" in selected:
        required += [Path(specs["tunnel"][0]), root / "config/frpc.toml"]
    missing = [str(p) for p in required if not p.exists()]
    if missing:
        raise SystemExit("Missing deployment prerequisites:\n" + "\n".join(missing))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument(
        "--services",
        nargs="+",
        choices=SERVICES,
        default=["api", "worker", "collector", "edge", "feeds", "enrichment", "model"],
    )
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=5012)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and print labels without restarting anything",
    )
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be 1–65535")
    root = args.root.resolve()
    specs = commands(root, args.host, args.port)
    validate(root, args.services, specs)
    domain = f"gui/{os.getuid()}"
    subprocess.run(
        ["launchctl", "print", domain], stdout=subprocess.DEVNULL, check=True
    )
    agents = Path.home() / "Library/LaunchAgents"
    if args.dry_run:
        print("Validated: " + ", ".join("org.seismicx." + s for s in args.services))
        return
    agents.mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)
    for service in args.services:
        label = f"org.seismicx.{service}"
        path = agents / f"{label}.plist"
        config = {
            "Label": label,
            "ProgramArguments": specs[service],
            "WorkingDirectory": str(root / ("models" if service == "model" else "app")),
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 10,
            "ExitTimeOut": 20,
            "EnvironmentVariables": {
                "PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                "PYTHONUNBUFFERED": "1",
                "OMP_NUM_THREADS": "4",
                "OPENBLAS_NUM_THREADS": "2",
                "NUMBA_NUM_THREADS": "4",
                "NO_PROXY": "127.0.0.1,localhost,::1",
            },
            "SoftResourceLimits": {"NumberOfFiles": 16384},
            "StandardOutPath": str(root / "logs" / f"{service}.log"),
            "StandardErrorPath": str(root / "logs" / f"{service}.log"),
        }
        # Validate every prerequisite before touching any running service.
        subprocess.run(
            ["launchctl", "bootout", f"{domain}/{label}"], capture_output=True
        )
        temporary = path.with_suffix(".plist.tmp")
        with temporary.open("wb") as handle:
            plistlib.dump(config, handle)
        temporary.replace(path)
        subprocess.run(["launchctl", "enable", f"{domain}/{label}"], check=True)
        subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
        print(f"Started {label}")


if __name__ == "__main__":
    main()
