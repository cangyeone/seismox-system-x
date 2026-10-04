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

    from backend.processes import application_commands

    result = application_commands(sys.executable, args.host, args.port)
    result.pop("collector")
    if not settings.edge_enabled:
        result.pop("edge")
        result.pop("edge-association")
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
    from backend.config import settings
    from backend.processes import probe_for
    from backend.watchdog import RecoveryPolicy, healthy
    from concurrent.futures import ThreadPoolExecutor

    policy = RecoveryPolicy()
    pool = ThreadPoolExecutor(max_workers=12)
    inspected = 0.0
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
            if stamp - inspected >= 2:

                def inspect(item):
                    name, child = item
                    process = child["process"]
                    pid = process.pid if process and process.poll() is None else None
                    ok = healthy(
                        name,
                        pid,
                        settings.data_dir,
                        probe_for(name, settings.service_base_port, args.port),
                    )
                    return name, process, pid, ok

                for name, process, pid, ok in pool.map(inspect, list(children.items())):
                    if policy.update(name, pid, ok):
                        print(
                            f"{name} lost progress; restarting only this module",
                            flush=True,
                        )
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                inspected = stamp
            time.sleep(0.5)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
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
