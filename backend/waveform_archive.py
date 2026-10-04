"""Removable archive tier. No mounted disk or slow disk can block live ingestion.

Only this node's dedicated, marked directory is writable. Directory descriptors
prevent an unplugged mount point from redirecting writes to the system disk.
"""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
import uuid

from .config import settings
from . import capture_store
from .db import _connection
from .liveness import beat
from .storage_policy import read as policy_read

GIB = 1024**3
MAX_COPY_BYTES = 128 * 1024**2
SCHEMA = """CREATE TABLE IF NOT EXISTS files (
 path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
 volume TEXT NOT NULL, name TEXT NOT NULL, sha256 TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'ready', archived_at REAL NOT NULL);
 CREATE INDEX IF NOT EXISTS archive_volume ON files(volume,status);
"""


@contextmanager
def ledger():
    with _connection(path=settings.data_dir / "archive.sqlite3", timeout=2) as con:
        con.executescript(SCHEMA)
        yield con


def receipt(path, stat=None):
    if not (settings.data_dir / "archive.sqlite3").exists():
        return None
    with ledger() as con:
        row = con.execute("SELECT * FROM files WHERE path=?", (str(path),)).fetchone()
        if row and (
            stat is None
            or (row["size"] == stat.st_size and row["mtime_ns"] == stat.st_mtime_ns)
        ):
            return dict(row)
    return None


def volume_check(mount):
    if not mount.is_dir() or mount.is_symlink() or not os.path.ismount(mount):
        raise OSError("外部硬盘未挂载；等待在配置位置重新接入")
    if mount.stat().st_dev == settings.data_dir.stat().st_dev:
        raise OSError("外部存储不能使用系统运行目录所在磁盘")


def _open_directory(parent, name, create=False):
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


@contextmanager
def volume(policy, create=False):
    mount = Path(policy.external_mount)
    volume_check(mount)
    initial = mount.stat()
    descriptors = []
    try:
        root = os.open(mount, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptors.append(root)
        if (os.fstat(root).st_dev, os.fstat(root).st_ino) != (
            initial.st_dev,
            initial.st_ino,
        ):
            raise OSError("外部磁盘在检查期间发生变化，稍后重试")
        archive = _open_directory(root, "SeismicX-waveforms", create)
        descriptors.append(archive)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", settings.node_id):
            raise ValueError("Invalid node identifier")
        node = _open_directory(archive, settings.node_id, create)
        descriptors.append(node)
        try:
            marker_fd = os.open(
                ".volume.json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=node
            )
        except FileNotFoundError:
            if not create:
                raise
            if os.listdir(node):
                raise ValueError("归档目录缺少磁盘标识且非空；请使用空的专用目录")
            # O_EXCL: never replace an existing volume identity.
            marker_fd = os.open(
                ".volume.json",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=node,
            )
            with os.fdopen(marker_fd, "w") as f:
                json.dump({"schema": 1, "id": uuid.uuid4().hex}, f)
                f.flush()
                os.fsync(f.fileno())
            os.fsync(node)
            marker_fd = os.open(
                ".volume.json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=node
            )
        with os.fdopen(marker_fd) as f:
            marker = json.loads(f.read(1024))
        if marker.get("schema") != 1 or not re.fullmatch(
            r"[a-f0-9]{32}", marker.get("id", "")
        ):
            raise ValueError("外部磁盘标识无效；未写入任何波形")
        yield node, marker["id"]
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def _free(fd):
    value = os.fstatvfs(fd)
    return value.f_bavail * value.f_frsize


def _metadata(fd, name):
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
    with os.fdopen(handle) as f:
        result = json.loads(f.read(16384))
    if result.get("schema") != 1 or result.get("name") != name[:-5] + ".mseed":
        raise ValueError("Invalid archive metadata")
    if not isinstance(result.get("size"), int) or result["size"] < 0:
        raise ValueError("Invalid archive length")
    return result


def inventory(fd):
    entries = []
    names = set(os.listdir(fd))
    # Only reserved filenames in this marked node directory are managed.
    for name in names:
        temporary = re.fullmatch(
            r"\.[a-f0-9]{64}\.(?:mseed|json)\.[a-f0-9]{32}\.part", name
        )
        orphan = (
            re.fullmatch(r"[a-f0-9]{64}\.mseed", name)
            and name[:-6] + ".json" not in names
        )
        if temporary or orphan:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_mtime < time.time() - 600:
                os.unlink(name, dir_fd=fd)
    for name in os.listdir(fd):
        if not re.fullmatch(r"[a-f0-9]{64}\.json", name):
            continue
        item = _metadata(fd, name)
        try:
            st = os.stat(item["name"], dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            with ledger() as con:
                evicted = con.execute(
                    "SELECT 1 FROM files WHERE name=? AND status='evicted'",
                    (item["name"],),
                ).fetchone()
            if not evicted:
                raise ValueError("外部波形文件缺失；请检查硬盘") from None
            os.unlink(
                name, dir_fd=fd
            )  # Finish an interrupted, already journaled eviction.
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size != item["size"]:
            raise ValueError("外部波形或清单损坏；暂停归档并保留现场")
        entries.append(item)
        if len(entries) % 256 == 0:
            beat("archive", ttl=120, phase="inventory", files=len(entries))
    return sorted(entries, key=lambda item: item["written_at"])


def _atomic_write(fd, name, data):
    temporary = "." + name + "." + uuid.uuid4().hex + ".part"
    handle = os.open(
        temporary,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
        0o600,
        dir_fd=fd,
    )
    try:
        with os.fdopen(handle, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=fd)
        except FileNotFoundError:
            pass


def _make_room(fd, volume_id, entries, policy, incoming):
    used = sum(e["size"] for e in entries)
    limit = policy.external_max_gb * GIB
    reserve = policy.external_reserve_gb * GIB
    if limit and incoming > limit:
        raise OSError("单个波形超过外部归档容量上限")
    evicted = 0
    while (limit and used + incoming > limit) or _free(fd) < reserve + incoming:
        if policy.external_full_mode == "pause" or not entries:
            raise OSError("外部空间不足，归档暂停；释放空间或换盘后自动继续")
        item = entries.pop(0)
        # Mark before unlink: a crash cannot make a deleted file look readable.
        with ledger() as con:
            con.execute(
                "UPDATE files SET status='evicted' WHERE volume=? AND name=?",
                (volume_id, item["name"]),
            )
        os.unlink(item["name"], dir_fd=fd)
        os.unlink(item["name"][:-6] + ".json", dir_fd=fd)
        os.fsync(fd)
        used -= item["size"]
        evicted += 1
        if evicted % 100 == 0:
            beat("archive", ttl=120, phase="reclaiming", evicted=evicted)
    return evicted


def _copy(path, fd, volume_id, entries, policy):
    from .service_runtime import capture_write_lock

    # Hold the capture lock only to open a stable inode and its committed boundary.
    # The potentially slow USB copy never holds the acquisition lock.
    with capture_write_lock():
        source = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        info = os.fstat(source)
        try:
            with capture_store.connect(timeout=2) as con:
                row = con.execute(
                    "SELECT size FROM archive_offsets WHERE path=?", (str(path),)
                ).fetchone()
                indexed = con.execute(
                    "SELECT 1 FROM waveform_files WHERE path=?", (str(path),)
                ).fetchone()
            if not row and not indexed:
                os.close(source)
                return 0, 0
            size = row["size"] if row else info.st_size
        except Exception:
            os.close(source)
            raise
    try:
        if size != info.st_size or size > MAX_COPY_BYTES:
            raise OSError("波形尚未完整提交或超过单文件归档限额")
        old = receipt(path, info)
        if old:
            return (
                0,
                0,
            )  # Already archived on this or an earlier disk; never recopy evicted data.
        evicted = _make_room(fd, volume_id, entries, policy, size)
        name = (
            hashlib.sha256(
                f"{path.name}:{size}:{info.st_mtime_ns}".encode()
            ).hexdigest()
            + ".mseed"
        )
        temporary = "." + name + "." + uuid.uuid4().hex + ".part"
        target = os.open(
            temporary,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
            0o600,
            dir_fd=fd,
        )
        digest = hashlib.sha256()
        try:
            with os.fdopen(target, "wb") as out:
                remaining = size
                last_progress = time.monotonic()
                while remaining:
                    chunk = os.read(source, min(1024**2, remaining))
                    if not chunk:
                        raise OSError("波形在归档期间被截短")
                    out.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                    if time.monotonic() - last_progress > 5:
                        beat(
                            "archive", ttl=120, phase="copying", bytes=size - remaining
                        )
                        last_progress = time.monotonic()
                out.flush()
                os.fsync(out.fileno())
            after = os.fstat(source)
            if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
                raise OSError("波形在归档期间变化；稍后重试")
            os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
            item = {
                "schema": 1,
                "name": name,
                "source": path.name,
                "size": size,
                "mtime_ns": info.st_mtime_ns,
                "sha256": digest.hexdigest(),
                "written_at": time.time(),
            }
            _atomic_write(fd, name[:-6] + ".json", json.dumps(item).encode())
            with ledger() as con:
                con.execute(
                    "INSERT INTO files VALUES (?,?,?,?,?,?,'ready',?) ON CONFLICT(path) DO UPDATE SET size=excluded.size,mtime_ns=excluded.mtime_ns,volume=excluded.volume,name=excluded.name,sha256=excluded.sha256,status='ready',archived_at=excluded.archived_at",
                    (
                        str(path),
                        size,
                        info.st_mtime_ns,
                        volume_id,
                        name,
                        digest.hexdigest(),
                        time.time(),
                    ),
                )
            entries.append(item)
            return size, evicted
        finally:
            try:
                os.unlink(temporary, dir_fd=fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(source)


def read_archived(path):
    """Verified fallback for a waveform whose local circular copy has expired."""
    policy = policy_read()
    if not policy.external_enabled:
        raise FileNotFoundError("External archive disabled")
    item = receipt(path)
    if not item or item["status"] != "ready":
        raise FileNotFoundError("No retained archive copy")
    try:
        with volume(policy) as (fd, volume_id):
            if item["volume"] != volume_id:
                raise FileNotFoundError("Waveform belongs to an offline disk")
            if (
                not re.fullmatch(r"[a-f0-9]{64}\.mseed", item["name"])
                or not 0 <= item["size"] <= MAX_COPY_BYTES
            ):
                raise ValueError("Invalid archive reference")
            handle = os.open(item["name"], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
            with os.fdopen(handle, "rb") as source:
                data = source.read(item["size"] + 1)
    except OSError as exc:
        raise FileNotFoundError("External waveform temporarily unavailable") from exc
    if len(data) != item["size"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
        raise ValueError("External waveform checksum mismatch")
    return data


def cycle():
    policy = policy_read()
    stamp = time.time()
    status = {
        "enabled": policy.external_enabled,
        "checked_at": stamp,
        "error": None,
        "state": "disabled",
        "copied_files": 0,
        "copied_bytes": 0,
        "evicted_files": 0,
    }
    try:
        if policy.external_enabled:
            with volume(policy, create=True) as (fd, volume_id):
                entries = inventory(fd)
                status.update(volume_id=volume_id, state="ready", free_bytes=_free(fd))
                before_free = _free(fd)
                status["evicted_files"] += _make_room(fd, volume_id, entries, policy, 0)
                local_files = []
                for path in (settings.data_dir / "waveforms").glob("*.mseed*"):
                    if path.is_symlink() or not path.is_file():
                        continue
                    try:
                        info = path.stat()
                    except FileNotFoundError:
                        continue
                    if info.st_mtime < stamp - 600:
                        local_files.append((path, info))
                candidates = []
                # Bound SQL lookups by the current local buffer, not years of disk receipts.
                for offset in range(0, len(local_files), 400):
                    batch = local_files[offset : offset + 400]
                    names = [str(path) for path, _ in batch]
                    marks = ",".join("?" for _ in names)
                    with ledger() as con:
                        known = {
                            r["path"]: (r["size"], r["mtime_ns"])
                            for r in con.execute(
                                "SELECT path,size,mtime_ns FROM files WHERE path IN ("
                                + marks
                                + ")",
                                names,
                            )
                        }
                    with capture_store.connect(timeout=2) as con:
                        committed = {
                            r["path"]
                            for r in con.execute(
                                "SELECT path FROM waveform_files WHERE path IN ("
                                + marks
                                + ") UNION SELECT path FROM archive_offsets WHERE path IN ("
                                + marks
                                + ")",
                                names + names,
                            )
                        }
                    for path, info in batch:
                        if str(path) in committed and known.get(str(path)) != (
                            info.st_size,
                            info.st_mtime_ns,
                        ):
                            candidates.append((info.st_mtime, path))
                    beat(
                        "archive",
                        ttl=120,
                        phase="planning",
                        inspected=min(offset + 400, len(local_files)),
                    )
                status["pending_files"] = len(candidates)
                for _, path in sorted(candidates)[:128]:
                    if status["copied_bytes"] >= 256 * 1024**2:
                        break
                    try:
                        size, evicted = _copy(path, fd, volume_id, entries, policy)
                    except FileNotFoundError:
                        continue  # Expired in the independent local ring.
                    status["copied_bytes"] += size
                    status["copied_files"] += int(size > 0)
                    status["evicted_files"] += evicted
                    beat(
                        "archive",
                        ttl=120,
                        phase="copying",
                        copied_files=status["copied_files"],
                    )
                status.update(
                    used_bytes=sum(e["size"] for e in entries),
                    free_bytes=_free(fd),
                    pending_files=max(0, len(candidates) - status["copied_files"]),
                )
                status["low_space"] = (
                    min(before_free, status["free_bytes"])
                    < policy.external_warning_gb * GIB
                )
                status["state"] = "warning" if status["low_space"] else "ready"
    except Exception as exc:
        status.update(
            error=(
                f"外部硬盘读写失败（错误码 {exc.errno}）；检查挂载和访问权限"
                if isinstance(exc, OSError) and exc.filename
                else str(exc)[:300]
            ),
            state="waiting",
            low_space=status.get("free_bytes", float("inf"))
            < policy.external_warning_gb * GIB,
        )
    capture_store.state("storage:external", status)
    return status


def main():
    from .service_runtime import service_lock

    capture_store.init_db()
    with ledger() as con:
        con.execute("PRAGMA journal_mode=WAL")
    with service_lock("archive"):
        while True:
            beat("archive", ttl=120, phase="checking")
            result = cycle()
            beat("archive", ttl=90, phase=result["state"])
            time.sleep(
                10 if result.get("pending_files") and not result["error"] else 30
            )


if __name__ == "__main__":
    main()
