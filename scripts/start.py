"""Development supervisor: independently restart failed services; stop with Ctrl-C."""

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def restart_delay(failures):
    return min(60, 2 ** min(failures, 6))


def commands(args):
    from backend.config import settings

    result = {
        "api": [
            sys.executable,
            "-m",
            "uvicorn",
            "backend.app:app",
            "--host",
            args.host,
            "--port",
            str(args.port),
            "--no-access-log",
        ],
        "worker": [sys.executable, "-m", "backend.worker"],
        "feeds": [sys.executable, "-m", "backend.feeds"],
        "enrichment": [sys.executable, "-m", "backend.enrichment"],
    }
    if args.collector != "none":
        result["collector"] = [
            sys.executable,
            "-m",
            "backend.collector",
            "--mode",
            args.collector,
        ]
        if args.auto_catalog:
            result["collector"].append("--auto-catalog")
    if settings.edge_enabled:
        result["edge"] = [sys.executable, "-m", "backend.edge.realtime"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--collector", choices=["none", "fdsn", "seedlink"], default="fdsn"
    )
    parser.add_argument("--auto-catalog", action="store_true")
    args = parser.parse_args()
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    children = {
        name: {"command": cmd, "process": None, "next": 0, "failures": 0}
        for name, cmd in commands(args).items()
    }
    print(f"SeismicX: http://{args.host}:{args.port}", flush=True)
    try:
        while not stopping:
            stamp = time.monotonic()
            for name, item in children.items():
                p = item["process"]
                if p and p.poll() is not None:
                    # Retire descendants in the failed service's own process group.
                    try:
                        os.killpg(p.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    item["failures"] = (
                        0 if stamp - item["started"] > 120 else item["failures"] + 1
                    )
                    delay = restart_delay(item["failures"])
                    item.update(process=None, next=stamp + delay)
                    print(
                        f"{name} exited {p.returncode}; restart in {delay}s", flush=True
                    )
                if item["process"] is None and stamp >= item["next"]:
                    item["process"] = subprocess.Popen(
                        item["command"], cwd=ROOT, start_new_session=True
                    )
                    item["started"] = stamp
            time.sleep(0.5)
    finally:
        groups = [item["process"] for item in children.values() if item["process"]]
        for p in groups:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 15
        for p in groups:
            try:
                p.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()


if __name__ == "__main__":
    main()
