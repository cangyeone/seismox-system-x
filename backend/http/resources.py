"""Per-module resource ownership: initialize and close only what the module uses."""

from contextlib import asynccontextmanager, AsyncExitStack
from ..config import settings
from ..db import init_db
from ..auth import init_auth
from ..runtime_settings import refresh


@asynccontextmanager
async def resources(app, role=None):
    init_db()
    init_auth()
    refresh()
    async with AsyncExitStack() as cleanup:
        if role in (None, "api"):
            from ..map_tiles import TileCache
            from ..event_literature import EventLiterature
            from .capture_status import CaptureStatus

            app.state.map_tiles = TileCache(settings.data_dir / "map-tiles")
            cleanup.push_async_callback(app.state.map_tiles.close)
            app.state.event_literature = EventLiterature()
            cleanup.push_async_callback(app.state.event_literature.close)
            app.state.capture_status = CaptureStatus()
            cleanup.callback(app.state.capture_status.close)
        if role is None:
            # Compatibility composition for tests and the optional aggregate app.
            from ..broadcast import BroadcastService

            app.state.broadcast = BroadcastService()
            app.state.briefs = app.state.broadcast.briefs
            app.state.waveforms = app.state.broadcast.waveforms
        elif role == "api":
            from ..event_briefs import BriefService

            app.state.briefs = (
                BriefService()
            )  # Producer only; consumer lives in briefs.
        elif role == "waveforms":
            from ..event_waves import WaveService

            app.state.waveforms = WaveService()
        if role in (None, "analysis"):
            from ..catalog_reports import CatalogReports

            app.state.catalog_reports = CatalogReports()
            cleanup.push_async_callback(app.state.catalog_reports.stop)
            app.state.model_relay_busy = 0
        yield
