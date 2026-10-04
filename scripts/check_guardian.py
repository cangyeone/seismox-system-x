"""Isolated macOS watchdog-hang drill; never targets production labels or data."""

import json
import os
from pathlib import Path
import plistlib
import signal
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]


def wait_for(callback, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = callback()
            if result:
                return result
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.25)
    raise RuntimeError("Guardian drill timed out")


def main():
    if sys.platform != "darwin":
        raise SystemExit("macOS launchd required")
    domain = f"gui/{os.getuid()}"
    prefix = "org.seismicx.verify." + uuid.uuid4().hex[:10]
    installed = []
    with tempfile.TemporaryDirectory(prefix="seismicx-guardian-") as temp:
        folder = Path(temp)
        config = folder / "watchdog.json"
        config.write_text(
            json.dumps(
                {
                    "data_dir": temp,
                    "services": {},
                    "watchdog": {"label": f"{domain}/{prefix}.watchdog"},
                }
            )
        )
        try:
            for name in ("watchdog", "guardian"):
                label = prefix + "." + name
                spec = {
                    "Label": label,
                    "ProgramArguments": [
                        sys.executable,
                        "-m",
                        "backend." + name,
                        "--config",
                        str(config),
                    ],
                    "WorkingDirectory": str(ROOT),
                    "RunAtLoad": True,
                    "EnvironmentVariables": {
                        "SEISMICX_DATA_DIR": temp,
                        "PYTHONDONTWRITEBYTECODE": "1",
                    },
                    "StandardOutPath": str(folder / (name + ".log")),
                    "StandardErrorPath": str(folder / (name + ".log")),
                }
                spec.update(
                    {"KeepAlive": True, "ThrottleInterval": 2}
                    if name == "watchdog"
                    else {"StartInterval": 15}
                )
                path = folder / (name + ".plist")
                path.write_bytes(plistlib.dumps(spec))
                installed.append(f"{domain}/{label}")
                subprocess.run(
                    ["launchctl", "bootstrap", domain, str(path)],
                    check=True,
                    capture_output=True,
                )

            def lease():
                return json.loads((folder / "heartbeats/watchdog.json").read_text())

            old = wait_for(lambda: lease()["pid"])
            wait_for(lambda: (folder / "guardian-state.json").is_file())
            started = time.monotonic()
            os.kill(old, signal.SIGSTOP)
            replacement = wait_for(
                lambda: lease()["pid"] if lease()["pid"] != old else None
            )
            elapsed = round(time.monotonic() - started, 2)
            wait_for(lambda: (folder / "diagnostics/guardian.jsonl").is_file())
            events = [
                json.loads(line)
                for line in (folder / "diagnostics/guardian.jsonl")
                .read_text()
                .splitlines()
            ]
            assert any(e["event"] == "restart" and e["ok"] for e in events)
            # An explicit maintenance stop must remain stopped even when checked again.
            subprocess.run(
                ["launchctl", "bootout", installed[0]], check=True, capture_output=True
            )
            previous = (folder / "guardian-state.json").stat().st_mtime_ns
            subprocess.run(
                ["launchctl", "kickstart", installed[1]],
                check=True,
                capture_output=True,
            )
            wait_for(
                lambda: (folder / "guardian-state.json").stat().st_mtime_ns != previous
            )
            assert (
                subprocess.run(
                    ["launchctl", "print", installed[0]], capture_output=True
                ).returncode
                != 0
            )
            print(
                json.dumps(
                    {
                        "ok": True,
                        "watchdog_hang_recovery_seconds": elapsed,
                        "watchdog_pid_changed": old != replacement,
                        "intentional_stop_preserved": True,
                    },
                    indent=2,
                )
            )
        finally:
            for label in reversed(installed):
                subprocess.run(
                    ["launchctl", "bootout", label], capture_output=True, timeout=20
                )


if __name__ == "__main__":
    main()
