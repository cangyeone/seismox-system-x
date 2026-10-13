"""Compute-only node supervisor for macOS/Linux; no web server or collector."""

import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from backend.config import settings
from backend.edge.leases import storage_identity
from backend.liveness import read, expired
from backend.service_runtime import service_lock


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--services",
        nargs="+",
        choices=[
            "edge",
            "edge-association",
            "worker",
            "magnitude",
            "quality",
            "refinement",
            "training",
        ],
        default=["edge", "worker"],
    )
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    if not settings.stream_cluster_enabled or not 1 <= args.workers <= 16:
        parser.error("Enable stream_cluster_enabled; workers must be 1–16")
    storage_identity()
    modules = {
        "edge": "backend.edge.realtime",
        "edge-association": "backend.edge.stream_association",
        "worker": "backend.worker",
        "magnitude": "backend.worker",
        "quality": "backend.worker",
        "refinement": "backend.worker",
        "training": "backend.worker",
    }
    commands = {}
    for name in dict.fromkeys(args.services):
        if name == "worker":
            for index in range(args.workers):
                slot = f"worker-{index + 1}"
                commands[slot] = [
                    sys.executable,
                    "-m",
                    modules[name],
                    "--id",
                    slot,
                    "--kinds",
                    "detect",
                    "relocate",
                    "sync",
                ]
        elif name in {"magnitude", "quality", "refinement", "training"}:
            commands[name] = [
                sys.executable,
                "-m",
                modules[name],
                "--id",
                name,
                "--kinds",
                *{
                    "magnitude": ["magnitude"],
                    "quality": ["quality"],
                    "refinement": ["refine"],
                    "training": ["dataset", "train"],
                }[name],
            ]
        else:
            commands[name] = [sys.executable, "-m", modules[name]]
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    children = {}

    def terminate(process):
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)

    with service_lock("compute-supervisor"):
        try:
            while not stopping:
                for name, command in commands.items():
                    previous = children.get(name)
                    if previous:
                        process, started = previous
                        if process.poll() is None and (
                            time.monotonic() - started < 60
                            or not expired(read(name), process.pid)
                        ):
                            continue
                        terminate(process)
                    print(f"Starting {name}", flush=True)
                    children[name] = (
                        subprocess.Popen(command, cwd=ROOT, start_new_session=True),
                        time.monotonic(),
                    )
                time.sleep(2)
        finally:
            for process, _ in children.values():
                terminate(process)


if __name__ == "__main__":
    main()
