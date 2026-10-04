"""Install independent supervised services for the current logged-in Mac user."""

import argparse
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import json

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from backend.processes import application_commands, probe_for
from backend.config import settings

APP_SERVICES = tuple(application_commands("python"))
SERVICES = (*APP_SERVICES, "model", "watchdog", "guardian", "tunnel")


def commands(root, host="0.0.0.0", port=5012):
    python = str(root / "venv/bin/python")
    return {
        **application_commands(python, host, port),
        "watchdog": [
            python,
            "-m",
            "backend.watchdog",
            "--config",
            str(root / "config/watchdog.json"),
        ],
        "guardian": [
            python,
            "-m",
            "backend.guardian",
            "--config",
            str(root / "config/watchdog.json"),
        ],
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
        default=[*APP_SERVICES, "model", "watchdog"],
    )
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=5012)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and print labels without restarting anything",
    )
    args = parser.parse_args()
    if "watchdog" in args.services and "guardian" not in args.services:
        args.services.append("guardian")
    if not 1 <= args.port <= 65535:
        parser.error("port must be 1–65535")
    if settings.service_base_port <= args.port <= settings.service_base_port + 3:
        parser.error("display port overlaps internal module ports")
    root = args.root.resolve()
    if Path(__file__).resolve().parents[2] != root / "app":
        parser.error("run the installer from the deployment's root/app checkout")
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
    (root / "config").mkdir(parents=True, exist_ok=True)
    watched = {
        name
        for name in APP_SERVICES
        if name in args.services or (agents / f"org.seismicx.{name}.plist").exists()
    }
    if "model" in args.services or (agents / "org.seismicx.model.plist").exists():
        watched.add("model")
    watch_config = {
        "data_dir": str(settings.data_dir),
        "watchdog": {"label": f"{domain}/org.seismicx.watchdog"},
        "services": {
            name: {
                "label": f"{domain}/org.seismicx.{name}",
                "probe": probe_for(name, settings.service_base_port, args.port),
            }
            for name in sorted(watched)
        },
    }
    if settings.database_url:
        for name, probe in {
            "postgres": None,
            "nats": "http://127.0.0.1:8222/healthz",
            "prometheus": "http://127.0.0.1:9090/-/ready",
            "alertmanager": "http://127.0.0.1:9093/-/ready",
        }.items():
            if (agents / f"org.seismicx.infra.{name}.plist").exists():
                watch_config["services"][name] = {
                    "label": f"{domain}/org.seismicx.infra.{name}",
                    "probe": probe,
                }
    config_path = root / "config/watchdog.json"
    temporary = config_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(watch_config, indent=2))
    temporary.replace(config_path)
    # Retire the old shared consumer before starting per-lane owners.
    if set(args.services) & {"briefs", "waveforms", "analysis"}:
        old = agents / "org.seismicx.enrichment.plist"
        subprocess.run(
            ["launchctl", "bootout", f"{domain}/org.seismicx.enrichment"],
            capture_output=True,
        )
        subprocess.run(
            ["launchctl", "disable", f"{domain}/org.seismicx.enrichment"],
            capture_output=True,
        )
        if old.exists():
            old.replace(old.with_suffix(".plist.retired"))
    # Stop all selected old versions first: the previous API owned port 5012.
    for service in args.services:
        subprocess.run(
            ["launchctl", "bootout", f"{domain}/org.seismicx.{service}"],
            capture_output=True,
        )
    ordered = sorted(
        args.services,
        key=lambda name: {
            "storage": -1,
            "display": 1,
            "watchdog": 2,
            "guardian": 3,
        }.get(name, 0),
    )
    for service in ordered:
        label = f"org.seismicx.{service}"
        path = agents / f"{label}.plist"
        config = {
            "Label": label,
            "ProgramArguments": specs[service],
            "WorkingDirectory": str(root / ("models" if service == "model" else "app")),
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 2 if service == "collector" else 5,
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
        if service == "guardian":
            config.pop("KeepAlive")
            config["StartInterval"] = 15
            config["ProcessType"] = "Background"
        temporary = path.with_suffix(".plist.tmp")
        with temporary.open("wb") as handle:
            plistlib.dump(config, handle)
        temporary.replace(path)
        subprocess.run(["launchctl", "enable", f"{domain}/{label}"], check=True)
        subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
        print(f"Started {label}")


if __name__ == "__main__":
    main()
