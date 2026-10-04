"""Pinned upstream sampler and initializer, without copying or altering their kernels."""

import hashlib
import importlib.util
from functools import lru_cache
from pathlib import Path
import sys
from ..config import settings

REVISION = "bc2e5292036635b35dfa6b6e54fec7e905d23643"
HASHES = {
    "locator.py": "ae9be959f35764f4c32c69eb990db8a31d1a8d60acd906af9544f7e300a5a1f5",
    "multistart.py": "a845791f020f8d2ca8cabe1b12d671afd1ed1c505b59d246af04ebd042589713",
}


def status():
    folder = settings.bayes_location_dir / "bayesloc"
    return {
        "revision": REVISION,
        "installed": all((folder / name).is_file() for name in HASHES),
        "projection_available": importlib.util.find_spec("pyproj") is not None,
    }


@lru_cache(maxsize=4)
def _load(path):
    folder = Path(path)
    for name, expected in HASHES.items():
        file = folder / "bayesloc" / name
        if (
            not file.is_file()
            or hashlib.sha256(file.read_bytes()).hexdigest() != expected
        ):
            raise RuntimeError(
                "Bayes Location 未安装或版本校验失败，请运行 scripts/install_location.py"
            )
    sys.path.insert(0, str(folder))
    from bayesloc import locator, multistart

    if Path(locator.__file__).resolve().parent != (folder / "bayesloc").resolve():
        raise RuntimeError("Bayes Location 导入路径冲突")
    return locator, multistart


def load():
    return _load(str(settings.bayes_location_dir.resolve()))
