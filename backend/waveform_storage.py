"""Local circular waveform buffer, with short deletion locks and protected evidence."""

import time
import shutil
from .config import settings
from .capture_store import connect, rows, state
from .storage_policy import read as policy_read

GIB = 1024**3


def storage_guard():
    from .service_runtime import retention_lock

    with retention_lock() as allowed:
        if allowed:
            return _storage_guard()
        if (
            shutil.disk_usage(settings.data_dir).free
            < policy_read().local_reserve_gb * GIB
        ):
            raise RuntimeError("备份保护期间本地空间不足，采集等待空间恢复")


def _storage_guard():
    policy = policy_read()
    stamp = time.time()
    cutoff = (
        stamp - policy.local_retention_hours * 3600
        if policy.local_retention_hours
        else None
    )
    # Keep capture independent of the catalog DB. Native mode permits 1 Hz,
    # therefore protect the worst supported physical window without DB reads.
    picker_history = 0
    if settings.edge_enabled and settings.inference_backend != "bm1684x":
        rate = (
            1
            if settings.pick_sampling_mode == "native"
            else settings.pick_sample_rate_hz
        )
        picker_history = (
            4 * settings.pick_window_samples / rate
            + settings.edge_max_input_lag_seconds
            + settings.edge_window_seconds
            + settings.edge_interval_seconds
            + 60
        )
    recent = stamp - max(
        600,
        settings.edge_window_seconds + settings.edge_input_delay_seconds + 60,
        picker_history,
    )
    root = settings.data_dir / "waveforms"
    root.mkdir(exist_ok=True)
    pinned = {r["path"] for r in rows("SELECT DISTINCT path FROM capture_file_pins")}
    files = []
    for path in root.glob("*.mseed*"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            files.append((path.stat(), path))
        except FileNotFoundError:
            pass
    used = sum(info.st_size for info, _ in files)
    limit, reserve = policy.local_max_gb * GIB, policy.local_reserve_gb * GIB
    free = shutil.disk_usage(settings.data_dir).free
    capacity_pressure = bool(limit and used >= limit)
    space_pressure = free < reserve
    target = limit * 0.9 if capacity_pressure else limit
    reserve_target = reserve + 0.5 * GIB if space_pressure else reserve
    deleted, removed, protected = 0, 0, 0
    missing_archive = 0
    from .waveform_archive import receipt
    from .service_runtime import capture_write_lock

    for original, path in sorted(files, key=lambda pair: pair[0].st_mtime):
        expired = cutoff is not None and original.st_mtime < cutoff
        pressure = bool(target and used > target) or free < reserve_target
        if not expired and not pressure:
            continue
        if str(path) in pinned or original.st_mtime > recent:
            protected += original.st_size
            continue
        with capture_write_lock(cleanup=True) as allowed:
            if not allowed or not path.exists():
                continue
            current = path.stat()
            if (current.st_mtime_ns, current.st_size) != (
                original.st_mtime_ns,
                original.st_size,
            ):
                continue
            with connect() as con:
                if con.execute(
                    "SELECT 1 FROM capture_file_pins WHERE path=? LIMIT 1", (str(path),)
                ).fetchone():
                    protected += current.st_size
                    continue
                archived = receipt(path, current) if policy.external_enabled else None
                # Preserve discoverability for the archive fallback, including offline disks.
                if not archived:
                    con.execute("DELETE FROM waveform_files WHERE path=?", (str(path),))
                con.execute("DELETE FROM archive_offsets WHERE path=?", (str(path),))
                path.unlink(missing_ok=True)
            if policy.external_enabled and not archived:
                missing_archive += 1
            deleted += 1
            removed += current.st_size
            used -= current.st_size
            # Hard-linked backup files may retain blocks: do not assume unlink frees disk.
            if free < reserve_target or deleted % 128 == 0:
                free = shutil.disk_usage(settings.data_dir).free
    free = shutil.disk_usage(settings.data_dir).free
    error = None
    if free < reserve:
        error = "本地可用空间低于保留值；可删除波形已清理，等待释放空间后自动恢复采集"
    elif limit and used >= limit:
        error = "循环缓冲达到容量上限；剩余波形仍在写入或等待处理，暂缓采集以保护数据"
    prior = state("storage:local") or {}
    report = {
        "checked_at": stamp,
        "used_bytes": used,
        "free_bytes": free,
        "deleted_files": deleted,
        "deleted_bytes": removed,
        "protected_bytes": protected,
        "pinned_files": len(pinned),
        "unarchived_expired_files": prior.get("unarchived_expired_files", 0)
        + missing_archive,
        "last_unarchived_expiry": stamp
        if missing_archive
        else prior.get("last_unarchived_expiry"),
        "low_space": free < policy.local_warning_gb * GIB,
        "error": error,
    }
    state("storage:local", report)
    if error:
        raise RuntimeError(error)
    return report
