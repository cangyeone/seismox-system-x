"""Event AI commentary is supervised independently from catalogue analysis/waves."""

import asyncio
import time
from .db import init_db
from .broadcast import BroadcastService
from .task_queue import recover
from .service_runtime import service_lock, supervise


async def run():
    service = BroadcastService()

    async def deadline():
        while True:
            if (
                service.ai_queue.claimed_at
                and time.monotonic() - service.ai_queue.claimed_at > 300
            ):
                raise TimeoutError("Event brief exceeded 300 seconds")
            await asyncio.sleep(2)

    await supervise(
        "briefs",
        [asyncio.create_task(service.ai_worker()), asyncio.create_task(deadline())],
    )


def main():
    init_db()
    with service_lock("presentation-briefs"):
        recover(("briefs",))
        asyncio.run(run())


if __name__ == "__main__":
    main()
