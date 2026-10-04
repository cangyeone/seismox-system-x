"""Pinned skill CLI, with an isolated ObsPy DD1 integration compatibility fix.

ObsPy simulate_seismometer requires a numeric water_level (default 600 dB).
The pinned skill passes None in its single-zero velocity-to-displacement step.
Map only that call to the documented default; response removal retains the
separately configured water level. No global patch escapes this subprocess.
"""

import hashlib
import runpy
import sys
from .config import settings

SCRIPT_SHA256 = "ee9113763d5dc939bf04abf5043e61df0e3b7378c1241829ced9ed09773b6b0b"
ADAPTER = "obspy-dd1-water-level-600-v1"


def main():
    import obspy.signal.invsim as invsim

    script = settings.skill_dir / "scripts/seismicx_catalog.py"
    if hashlib.sha256(script.read_bytes()).hexdigest() != SCRIPT_SHA256:
        raise RuntimeError("震级 skill 源码校验失败，请安装固定版本")
    original = invsim.simulate_seismometer

    def compatible(*args, **kwargs):
        if kwargs.get("water_level", 600.0) is None:
            paz = kwargs.get("paz_remove") or {}
            if paz.get("zeros") != [0j] or paz.get("poles") != []:
                raise ValueError("Unexpected None water level outside DD1 integration")
            kwargs["water_level"] = 600.0
        return original(*args, **kwargs)

    invsim.simulate_seismometer = compatible
    sys.path.insert(0, str(script.parent))
    sys.argv = [str(script), "magnitude-ml", *sys.argv[1:]]
    try:
        runpy.run_path(str(script), run_name="__main__")
    finally:
        invsim.simulate_seismometer = original


if __name__ == "__main__":
    main()
