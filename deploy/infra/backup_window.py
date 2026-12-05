"""Shared source and offsite scheduling policy for full backups."""

from datetime import datetime, timedelta
import os
import signal
import subprocess
import time
from contextlib import suppress
from zoneinfo import ZoneInfo


LOW_TRAFFIC = ZoneInfo("Asia/Shanghai")


class BackupDeferred(RuntimeError):
    pass


def full_window(stamp=None, *, minimum_minutes=0):
    local = (
        datetime.now(LOW_TRAFFIC) if stamp is None else stamp.astimezone(LOW_TRAFFIC)
    )
    end = local.replace(hour=5, minute=0, second=0, microsecond=0)
    return local.hour >= 2 and end - local > timedelta(minutes=minimum_minutes)


def guarded_run(args, check_health, *, timeout, interval=5, **options):
    """Stop work and release locks on a bad health sample. Retry from a safe stage."""
    check_health()
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        [str(a) for a in args], start_new_session=True, **options
    ) as process:
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Backup step timed out")
                try:
                    status = process.wait(timeout=min(interval, remaining))
                    if status:
                        raise subprocess.CalledProcessError(status, args)
                    return
                except subprocess.TimeoutExpired:
                    check_health()
        except BaseException:
            if process.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
            raise
