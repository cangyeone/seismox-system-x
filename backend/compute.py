"""Hardware-neutral, cross-process admission control for local inference."""

import fcntl
import time
from contextlib import contextmanager
from .config import settings


@contextmanager
def inference_lease(timeout=120):
    # Keep the filename compatible across rolling upgrades of existing workers.
    with (settings.data_dir / "npu.lock").open("a") as handle:
        until = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise TimeoutError("本地计算资源正忙，请稍后重试")
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
