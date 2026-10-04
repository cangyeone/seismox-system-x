"""Independent consumer for broadcast briefs, waveform cards and catalog reports."""

import asyncio
from contextlib import ExitStack
from .db import init_db
from .service_runtime import service_lock, supervise
from .task_queue import recover


async def run():
    from .broadcast import BroadcastService
    from .catalog_reports import CatalogReports

    broadcast, reports = BroadcastService(), CatalogReports()
    broadcast.start()
    reports.start()
    await supervise("enrichment", [*broadcast.tasks, reports.worker])


def main():
    init_db()
    with ExitStack() as locks:
        for name in (
            "enrichment",
            "presentation-briefs",
            "presentation-waves",
            "presentation-reports",
        ):
            locks.enter_context(service_lock(name))
        recover()
        asyncio.run(run())


if __name__ == "__main__":
    main()
