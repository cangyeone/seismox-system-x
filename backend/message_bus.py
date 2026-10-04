"""Composition root; domain consumers depend only on ports.queue.MessageBus."""

from .config import settings


def backend_name():
    return (
        settings.queue_backend
        if settings.queue_backend != "auto"
        else "jetstream"
        if settings.nats_url
        else "disabled"
    )


def enabled():
    return backend_name() != "disabled"


async def open_bus():
    if backend_name() == "local":
        from .adapters.local_queue import LocalMessageBus

        return LocalMessageBus(settings.data_dir / "local-messages.sqlite3")
    if backend_name() == "jetstream":
        from .adapters.jetstream import JetStreamBus, session

        return JetStreamBus(*await session())
    raise RuntimeError("Message transport is disabled")
