"""Install the pinned Bayesian locator independently of picker dependencies."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.install_algorithms import install
from backend.config import settings
from backend.location.upstream import REVISION, load

if __name__ == "__main__":
    install(
        settings.bayes_location_dir,
        repo="https://github.com/cangyeone/bayes_location.git",
        revision=REVISION,
    )
    load()
    print("Bayes Location verified: " + REVISION)
