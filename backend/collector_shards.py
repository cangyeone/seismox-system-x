"""Restart only the failed ingestion shard, with independent progress deadlines."""

import multiprocessing
import os
import threading
import time
from argparse import Namespace
from .config import settings
from .liveness import read, expired


def shard_main(args):
    from .service_runtime import service_lock
    from .seedlink4 import run

    parent = os.getppid()

    def parent_guard():
        while True:
            if os.getppid() != parent:
                os._exit(1)  # Never leave an orphan appending waveforms.
            time.sleep(1)

    threading.Thread(target=parent_guard, daemon=True).start()
    with service_lock(f"collector-shard-{args.shard}"):
        run(args)


class ShardSupervisor:
    def __init__(self, args, target=shard_main, context=None, data_dir=None):
        self.args, self.target = args, target
        self.context = context or multiprocessing.get_context("spawn")
        self.data_dir = data_dir or settings.data_dir
        self.entries = [
            {"process": None, "next": 0, "failures": 0, "restarts": 0, "reason": None}
            for _ in range(args.shards)
        ]

    def tick(self, stamp=None):
        stamp = time.monotonic() if stamp is None else stamp
        for shard, entry in enumerate(self.entries):
            process = entry["process"]
            if process:
                lease = read(f"collector-shard-{shard}", self.data_dir)
                stalled = stamp - entry[
                    "started"
                ] > settings.collector_shard_timeout_seconds and expired(
                    lease, process.pid, stamp
                )
                if not process.is_alive() or stalled:
                    entry["reason"] = (
                        "lost_progress" if process.is_alive() else "process_exit"
                    )
                    self.stop_process(process)
                    entry["failures"] = (
                        0 if stamp - entry["started"] > 120 else entry["failures"] + 1
                    )
                    entry.update(
                        process=None,
                        next=stamp + min(10, 0.5 * 2 ** min(entry["failures"] - 1, 5)),
                        restarts=entry["restarts"] + 1,
                    )
            if entry["process"] is None and stamp >= entry["next"]:
                config = Namespace(**vars(self.args), shard=shard)
                child = self.context.Process(
                    target=self.target, args=(config,), name=f"seedlink-{shard}"
                )
                child.start()
                entry.update(process=child, started=stamp)
        return [
            {
                "shard": i,
                "pid": e["process"].pid if e["process"] else None,
                "restarts": e["restarts"],
                "last_restart_reason": e["reason"],
            }
            for i, e in enumerate(self.entries)
        ]

    @staticmethod
    def stop_process(process):
        if process.is_alive():
            process.terminate()
        process.join(timeout=0.5)
        if process.is_alive():
            process.kill()
            process.join(timeout=1)
        if process.is_alive():
            raise RuntimeError(
                "Failed to stop ingestion shard; refuse a duplicate writer"
            )

    def close(self):
        for entry in self.entries:
            if entry["process"]:
                self.stop_process(entry["process"])
