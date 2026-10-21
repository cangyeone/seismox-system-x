"""Detect hung modules; launchd handles exits, this watchdog handles lost progress."""

import argparse
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import httpx
from .liveness import read, expired, beat
from .telemetry import journal


class RecoveryPolicy:
    def __init__(self, grace=45, threshold=3):
        self.grace, self.threshold = grace, threshold
        self.records = {}

    def update(self, name, pid, healthy, stamp=None):
        stamp = time.monotonic() if stamp is None else stamp
        old = self.records.get(name, {})
        if not pid:
            self.records.pop(name, None)
            return False
        if old.get("pid") != pid:
            old = {
                "pid": pid,
                "started": stamp,
                "failures": 0,
                "restarts": old.get("restarts", 0),
                "next": old.get("next", 0),
            }
            self.records[name] = old
        if healthy:
            old["failures"] = 0
            if stamp - old["started"] > 120:
                old["restarts"] = 0
            return False
        old["failures"] += 1
        if (
            stamp - old["started"] < self.grace
            or old["failures"] < self.threshold
            or stamp < old["next"]
        ):
            return False
        old["restarts"] += 1
        old["next"] = stamp + min(60, 2 ** min(old["restarts"], 6))
        old["failures"] = 0
        return True


def launchd_pid(label):
    result = subprocess.run(
        ["launchctl", "print", label], capture_output=True, text=True, timeout=3
    )
    match = re.search(r"^\s*pid = (\d+)\s*$", result.stdout, re.MULTILINE)
    return int(match[1]) if result.returncode == 0 and match else None


def healthy(name, pid, data_dir, probe=None):
    if not pid:
        return False
    # The model has its own HTTP server; app modules also publish progress leases.
    infrastructure = name in {"postgres", "nats", "prometheus", "alertmanager"}
    if name != "model" and not infrastructure and expired(read(name, data_dir), pid):
        return False
    if name == "postgres":
        try:
            return (
                subprocess.run(
                    [
                        "/opt/homebrew/opt/postgresql@18/bin/pg_isready",
                        "-h",
                        str(Path(data_dir).parent / "infra/socket"),
                        "-p",
                        "55432",
                        "-U",
                        "seismicx_admin",
                        "-d",
                        "seismicx",
                        "-t",
                        "1",
                    ],
                    capture_output=True,
                    timeout=2,
                ).returncode
                == 0
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
    if probe:
        try:
            with httpx.Client(timeout=1.5, trust_env=False) as client:
                return client.get(probe).status_code == 200
        except httpx.HTTPError:
            return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    data_dir = Path(config["data_dir"])
    policy = RecoveryPolicy()
    statuses = {}
    target = data_dir / "watchdog-state.json"
    try:
        saved = json.loads(target.read_text())["services"]
        statuses = {
            name: value
            for name, value in saved.items()
            if name in config["services"] and isinstance(value, dict)
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    with ThreadPoolExecutor(max_workers=12) as pool:
        while True:
            started = time.monotonic()
            beat("watchdog", ttl=15)

            def inspect(item):
                name, spec = item
                try:
                    pid = launchd_pid(spec["label"])
                    return (
                        name,
                        spec,
                        pid,
                        healthy(name, pid, data_dir, spec.get("probe")),
                    )
                except (OSError, subprocess.TimeoutExpired):
                    return name, spec, None, False

            for name, spec, pid, ok in pool.map(inspect, config["services"].items()):
                value = {"pid": pid, "healthy": ok, "checked_at": time.time()}
                previous = statuses.get(name, {})
                count = previous.get("restart_count", 0)
                value["restart_count"] = (
                    count if isinstance(count, int) and count >= 0 else 0
                )
                last = previous.get("last_restart")
                value["last_restart"] = last if isinstance(last, (int, float)) else None
                if previous.get("healthy") != ok:
                    journal("watchdog").emit(
                        {
                            "event": "health_changed",
                            "module": name,
                            "healthy": ok,
                            "service_pid": pid,
                        }
                    )
                if policy.update(name, pid, ok):
                    # Never bootstrap an intentionally booted-out/stopped service.
                    try:
                        if launchd_pid(spec["label"]) == pid:
                            result = subprocess.run(
                                ["launchctl", "kickstart", "-k", spec["label"]],
                                capture_output=True,
                                timeout=5,
                            )
                            value.update(
                                restart_count=value["restart_count"]
                                + (result.returncode == 0),
                                last_restart=time.time(),
                                reason="lost_progress",
                                restart_ok=result.returncode == 0,
                            )
                            print(
                                f"Recover {name}: lost progress; restart_ok={result.returncode == 0}",
                                flush=True,
                            )
                    except (OSError, subprocess.TimeoutExpired):
                        value["restart_ok"] = False
                    journal("watchdog").emit(
                        {
                            "event": "restart",
                            "module": name,
                            "old_pid": pid,
                            "ok": value.get("restart_ok", False),
                        }
                    )
                statuses[name] = value
            temp = target.with_suffix(".tmp")
            temp.write_text(
                json.dumps({"checked_at": time.time(), "services": statuses})
            )
            temp.replace(target)
            time.sleep(max(0.2, 2 - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
