"""Atomically install the pinned catalog skill; failed downloads never occupy target."""

import argparse
from pathlib import Path
import shutil
import subprocess
import tempfile

REVISION = "eebb87878ae27fbc8e33214c38c44fdeff9ba07b"
REPO = "https://github.com/cangyeone/seismicx-catalog-skill.git"


def install(target, *, repo=REPO, revision=REVISION):
    target = Path(target).resolve()
    if target.exists():
        current = subprocess.check_output(
            ["git", "-C", str(target), "rev-parse", "HEAD"], text=True
        ).strip()
        if current != revision:
            raise ValueError(
                "Existing engine has a different revision; preserve it and choose a new target"
            )
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="." + target.name + "-", dir=target.parent))
    try:
        subprocess.run(["git", "init", "--quiet", str(staging)], check=True)
        subprocess.run(
            ["git", "-C", str(staging), "remote", "add", "origin", repo], check=True
        )
        subprocess.run(
            ["git", "-C", str(staging), "fetch", "--depth", "1", "origin", revision],
            check=True,
            timeout=600,
        )
        subprocess.run(
            ["git", "-C", str(staging), "checkout", "--quiet", "--detach", revision],
            check=True,
        )
        # Another installer may have won; never replace an existing installation.
        if target.exists():
            raise FileExistsError("Target was created by another installer; retry")
        staging.rename(target)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", default="external/seismicx-catalog")
    args = parser.parse_args()
    target = install(args.target)
    print(f"SeismicX catalog ready: {target} @ {REVISION}")
