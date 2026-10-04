"""Reference catalogues and station inventory sync independent of the web API."""

import asyncio
from .config import settings
from .db import init_db, state, now
from .service_runtime import service_lock, supervise


async def station_inventory():
    from .sources import sync_stations

    while True:
        try:
            result = await asyncio.to_thread(sync_stations)
            state("source:stations", {"ok": True, **result})
        except Exception as exc:
            previous = state("source:stations") or {}
            state(
                "source:stations",
                {
                    **previous,
                    "ok": False,
                    "error_type": type(exc).__name__,
                    "attempted_at": now(),
                },
            )
        await asyncio.sleep(max(300, settings.sync_seconds))


async def observe_only():
    from .broadcast_feed_store import observe_events
    from .db import one

    await asyncio.to_thread(
        observe_events, not one("SELECT event_id FROM broadcast_seen LIMIT 1")
    )
    while True:
        await asyncio.to_thread(observe_events)
        await asyncio.sleep(3)


async def run():
    from .broadcast_feeds import run_feeds

    tasks = (
        [asyncio.create_task(run_feeds()), asyncio.create_task(station_inventory())]
        if settings.auto_sync
        else [asyncio.create_task(observe_only())]
    )
    await supervise("feeds", tasks)


def main():
    init_db()
    with service_lock("feeds"):
        asyncio.run(run())


if __name__ == "__main__":
    main()
