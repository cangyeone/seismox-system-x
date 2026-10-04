"""Compatibility facade for the aggregate development app; production uses one lane each."""

import asyncio
from .event_briefs import (
    BriefService,
    brief_key as brief_key,
    model_profile as model_profile,
)
from .event_waves import WaveService
from .presentation_keys import fingerprint as fingerprint
from .presentation_store import cached as cached, save as save


class BroadcastService:
    def __init__(self):
        self.briefs = BriefService()
        self.waveforms = WaveService()
        self.ai_queue = self.briefs.ai_queue
        self.wave_queue = self.waveforms.wave_queue
        self.tasks = []

    async def brief(self, event, prepare=False):
        return await self.briefs.brief(event, prepare)

    def waves(self, event, prepare=False):
        return self.waveforms.waves(event, prepare)

    async def ai_worker(self):
        await self.briefs.ai_worker()

    async def wave_worker(self):
        await self.waveforms.wave_worker()

    def start(self):
        self.tasks = [
            asyncio.create_task(self.ai_worker()),
            asyncio.create_task(self.wave_worker()),
        ]

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
