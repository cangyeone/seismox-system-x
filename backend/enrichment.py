"""Independent consumer for broadcast briefs, waveform cards and catalog reports."""

import asyncio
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
    with service_lock("enrichment"):
        recover()
        asyncio.run(run())


if __name__ == "__main__":
    main()
