"""Short-lived launchd timer checks the watchdog itself, independently of SQLite."""

import argparse
import json
import math
import subprocess
import time
from pathlib import Path
from .liveness import beat
from .service_runtime import service_lock
from .telemetry import journal
from .watchdog import RecoveryPolicy, healthy, launchd_pid


def check(config):
    data_dir = Path(config["data_dir"])
    spec = config["watchdog"]
    target = data_dir / "guardian-state.json"
    policy = RecoveryPolicy(grace=30, threshold=2)
    try:
        record = json.loads(target.read_text())
        previous = record["policy"]["watchdog"]
        if all(
            isinstance(previous[k], (int, float)) and math.isfinite(previous[k])
            for k in ("pid", "started", "failures", "restarts", "next")
        ):
            policy.records = {"watchdog": previous}
    except (OSError, ValueError, TypeError, KeyError):
        pass
    pid = launchd_pid(spec["label"])
    ok = healthy("watchdog", pid, data_dir)
    # Monotonic clocks from a prior boot must not postpone recovery indefinitely.
    previous = policy.records.get("watchdog", {})
    if previous.get("started", 0) > time.monotonic():
        policy.records.clear()
    recovered = False
    if policy.update("watchdog", pid, ok) and launchd_pid(spec["label"]) == pid:
        result = subprocess.run(
            ["launchctl", "kickstart", "-k", spec["label"]],
            capture_output=True,
            timeout=8,
        )
        recovered = result.returncode == 0
        journal("guardian").emit(
            {"event": "restart", "module": "watchdog", "old_pid": pid, "ok": recovered}
        )
    value = {
        "checked_at": time.time(),
        "pid": pid,
        "healthy": ok,
        "restarted": recovered,
        "policy": policy.records,
    }
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(value))
    temporary.replace(target)
    beat("guardian", ttl=60)
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    with service_lock("guardian"):
        check(json.loads(args.config.read_text()))


if __name__ == "__main__":
    main()
