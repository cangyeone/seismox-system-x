"""Waveform retention and disk capacity accounting, independent of ingestion transports."""

import time
import shutil
from .config import settings
from .capture_store import connect


def storage_guard():
    from .service_runtime import retention_lock

    with retention_lock() as allowed:
        if allowed:
            return _storage_guard()
        if shutil.disk_usage(settings.data_dir).free < 2 * 1024**3:
            raise RuntimeError("磁盘可用空间低于 2 GiB，暂停采集")


def _storage_guard():
    retention = (
        settings.waveform_retention_hours * 3600
        if settings.edge_enabled
        else settings.waveform_retention_days * 86400
    )
    cutoff = time.time() - retention
    root = settings.data_dir / "waveforms"
    root.mkdir(exist_ok=True)
    # Only expire collector cache; scientific run inputs remain immutable.
    from .capture_store import rows

    pinned = (
        {r["path"] for r in rows("SELECT DISTINCT path FROM capture_file_pins")}
        if settings.capture_spool
        else set()
    )
    for path in root.glob("*.mseed*"):
        if str(path) in pinned:
            continue
        if path.stat().st_mtime < cutoff:
            from .service_runtime import capture_write_lock

            with capture_write_lock(cleanup=True) as allowed:
                if not allowed or not path.exists() or path.stat().st_mtime >= cutoff:
                    continue
                with connect() as db:
                    if (
                        settings.capture_spool
                        and db.execute(
                            "SELECT 1 FROM capture_file_pins WHERE path=? LIMIT 1",
                            (str(path),),
                        ).fetchone()
                    ):
                        continue
                    db.execute("DELETE FROM waveform_files WHERE path=?", (str(path),))
                    db.execute("DELETE FROM archive_offsets WHERE path=?", (str(path),))
                path.unlink(missing_ok=True)
    if shutil.disk_usage(settings.data_dir).free < 2 * 1024**3:
        raise RuntimeError("磁盘可用空间低于 2 GiB，暂停采集")
    used = sum(p.stat().st_size for p in settings.data_dir.rglob("*.mseed*"))
    if used >= settings.waveform_disk_limit_gb * 1024**3:
        raise RuntimeError("波形存储达到容量上限，采集暂停；请归档 run 数据或增加容量")
