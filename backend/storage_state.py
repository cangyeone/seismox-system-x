"""Read-only storage readiness contract; collectors never import the maintenance process."""

from .liveness import read, expired
from .capture_store import state


def problem():
    """Fail closed when disk checks stop; let their owner recover independently."""
    lease = read("storage")
    if not lease or expired(lease, lease.get("pid")):
        return "存储检查等待恢复，采集暂缓"
    return (state("collector-storage") or {}).get("error")
