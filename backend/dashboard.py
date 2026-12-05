"""Last successful public home data, owned by the independent display process."""

import asyncio
from datetime import datetime, timezone

import httpx


ROUTES = {
    "overview": "/api/overview",
    "stations": "/api/stations",
    "events": "/api/events?limit=200",
}


class Dashboard:
    def __init__(self, client, origin):
        self.client = client
        self.origin = origin
        self.data = {}
        self.timestamps = {}
        self.delayed = set(ROUTES)

    async def fetch(self, name, path):
        try:
            async with asyncio.timeout(2.5):
                response = await self.client.get(
                    self.origin + path, headers={"Cookie": ""}
                )
                response.raise_for_status()
                value = response.json()
                if not isinstance(value, list if name == "stations" else dict):
                    raise ValueError("Unexpected dashboard response")
            self.data[name] = value
            self.timestamps[name] = datetime.now(timezone.utc).isoformat()
            self.delayed.discard(name)
        except (httpx.HTTPError, TimeoutError, ValueError):
            self.delayed.add(name)

    async def refresh(self):
        while True:
            await asyncio.gather(
                *(self.fetch(name, path) for name, path in ROUTES.items())
            )
            await asyncio.sleep(6)

    def snapshot(self):
        return {
            **self.data,
            "updated_at": self.timestamps,
            "delayed": [name for name in ROUTES if name in self.delayed],
        }
