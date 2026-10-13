"""JetStream-specific lifecycle and acknowledgement details."""

import nats
from nats.js.api import (
    StreamConfig,
    ConsumerConfig,
    AckPolicy,
    StorageType,
    DiscardPolicy,
    RetentionPolicy,
)
from nats.errors import TimeoutError as NatsTimeout
from nats.js.errors import NotFoundError
from ..config import settings

STREAM = "SEISMICX"


async def session():
    nc = await nats.connect(
        settings.nats_url,
        token=settings.nats_token or None,
        connect_timeout=2,
        reconnect_time_wait=1,
        max_reconnect_attempts=10,
        pending_size=4 * 1024 * 1024,
    )
    js = nc.jetstream(timeout=3)
    try:
        try:
            info = await js.stream_info(STREAM)
            if info.config.num_replicas != settings.nats_replicas:
                raise ValueError("JetStream replica mismatch; migrate the stream explicitly before starting")
        except NotFoundError:
            await js.add_stream(
                config=StreamConfig(
                    name=STREAM,
                    subjects=["seismicx.>"],
                    storage=StorageType.FILE,
                    max_bytes=1024**3,
                    max_age=7 * 86400,
                    max_msg_size=262144,
                    discard=DiscardPolicy.NEW,
                    retention=RetentionPolicy.WORK_QUEUE,
                    duplicate_window=120,
                    num_replicas=settings.nats_replicas,
                )
            )
    except BaseException:
        await nc.close()
        raise
    return nc, js


class JetStreamDelivery:
    def __init__(self, message):
        self.message, self.data = message, message.data
        self.attempts = message.metadata.num_delivered

    async def ack(self):
        await self.message.ack_sync(timeout=3)

    async def retry(self, delay):
        await self.message.nak(delay=delay)

    async def discard(self):
        await self.message.term()

    async def extend(self):
        await self.message.in_progress()


class JetStreamBus:
    def __init__(self, nc, js):
        self.nc, self.js, self.subscriptions = nc, js, {}

    @property
    def connected(self):
        return self.nc.is_connected

    async def publish(self, subject, data, message_id):
        await self.js.publish(subject, data, headers={"Nats-Msg-Id": message_id})

    async def receive(self, subject, consumer):
        key = (subject, consumer)
        if key not in self.subscriptions:
            self.subscriptions[key] = await self.js.pull_subscribe(
                subject,
                durable=consumer,
                stream=STREAM,
                config=ConsumerConfig(
                    durable_name=consumer,
                    ack_policy=AckPolicy.EXPLICIT,
                    ack_wait=60,
                    max_deliver=-1,
                    max_ack_pending=16,
                    filter_subject=subject,
                ),
            )
        try:
            messages = await self.subscriptions[key].fetch(1, timeout=1)
        except NatsTimeout:
            return None
        return JetStreamDelivery(messages[0]) if messages else None

    async def close(self):
        await self.nc.close()
