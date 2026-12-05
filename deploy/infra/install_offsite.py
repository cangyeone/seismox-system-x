"""Install independent pull backup/weekly restore drill on the operator's Mac."""

import argparse
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys


def install(root, host, remote, python):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    for name in ["offsite.py", "backup_window.py", "restore_drill.py"]:
        shutil.copy2(Path(__file__).parent / name, root / name)
    (root / "bin").mkdir(exist_ok=True)
    shutil.copy2("/opt/homebrew/bin/restic", root / "bin/restic")
    label = "org.seismicx.offsite"
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", domain + "/" + label], capture_output=True)
    args = [
        str(python),
        str(root / "offsite.py"),
        "--root",
        str(root),
        "--host",
        host,
        "--remote",
        remote,
    ]
    spec = {
        "Label": label,
        "ProgramArguments": args,
        "RunAtLoad": True,
        "StartInterval": 900,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
        "WorkingDirectory": str(root),
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/bin:/bin",
            "LC_ALL": "C",
        },
        "StandardOutPath": str(root / "backup.log"),
        "StandardErrorPath": str(root / "backup.log"),
    }
    target = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    target.write_bytes(plistlib.dumps(spec))
    target.chmod(0o600)
    subprocess.run(["launchctl", "bootstrap", domain, target], check=True)
    print("Installed " + label)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--host", default="mini")
    p.add_argument("--remote", default="/Users/yuziye/SeismicX")
    p.add_argument("--python", type=Path, default=Path(sys.executable))
    a = p.parse_args()
    install(a.root, a.host, a.remote, a.python)
