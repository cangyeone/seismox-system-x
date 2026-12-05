"""Exclusive process ownership, observable heartbeats and graceful async shutdown."""

import asyncio
import fcntl
import os
import signal
from contextlib import contextmanager
from .config import settings
from .db import STORAGE_ERRORS, state, now
from .liveness import beat


@contextmanager
def capture_write_lock(*, cleanup=False):
    """Concurrent writers may append separate files; cleanup never races an append."""
    with (settings.data_dir / "capture-write.lock").open("a") as handle:
        try:
            fcntl.flock(
                handle, (fcntl.LOCK_EX | fcntl.LOCK_NB) if cleanup else fcntl.LOCK_SH
            )
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def service_lock(name):
    with (settings.data_dir / (name + ".lock")).open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"{name} 已有运行实例，拒绝重复启动") from None
        yield


async def supervise(name, tasks):
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    async def heartbeat():
        while True:
            await asyncio.to_thread(beat, name)
            try:
                await asyncio.to_thread(state, name, {"heartbeat": now(), "pid": os.getpid()})
            except STORAGE_ERRORS:
                # A failed optional database heartbeat must not restart the worker.
                pass
            await asyncio.sleep(5)

    tasks = [*tasks, asyncio.create_task(heartbeat())]
    stopping = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait(
            [*tasks, stopping], return_when=asyncio.FIRST_COMPLETED
        )
        if stopping not in done:
            for task in done:
                task.result()
            raise RuntimeError(f"{name} 后台任务提前退出")
    finally:
        for task in [*tasks, stopping]:
            task.cancel()
        await asyncio.gather(*tasks, stopping, return_exceptions=True)
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)


@contextmanager
def retention_lock():
    """Backup briefly pins evidence paths while building its private hard-link snapshot."""
    with (settings.data_dir / "backup.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
