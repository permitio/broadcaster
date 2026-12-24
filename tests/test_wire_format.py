"""What other programs on the broker see, and what they may send.

Processes with different versions of Broadcaster share a broker during an upgrade, so the
channel names and the bytes must not change.
"""

import asyncio
import os
from uuid import uuid4

import asyncpg
import pytest

from broadcaster import Broadcast, Event
from tests.helpers import within

pytestmark = pytest.mark.integration

TEXT = 'שלום 😀 "%25" \\x00\r\n'
TEXT_BYTES = TEXT.encode()


@pytest.fixture
def channel() -> str:
    return f"Wire.Format-{uuid4().hex}"


@pytest.mark.redis
async def test_redis(channel: str) -> None:
    from redis.asyncio import Redis  # noqa: PLC0415 - only this test needs the driver.

    channel = f'{channel} שלום:"%41"'
    url = os.getenv("BROADCASTER_REDIS_URL", "redis://localhost:6379")
    async with Redis.from_url(url) as other, other.pubsub() as listener:
        await listener.subscribe(channel)
        await within(listener.get_message(timeout=5))
        async with Broadcast(url) as broadcast, broadcast.subscribe(channel) as subscriber:
            await broadcast.publish(channel, TEXT)
            seen = await within(listener.get_message(timeout=5))
            assert (seen["channel"], seen["data"]) == (channel.encode(), TEXT_BYTES)
            assert await within(subscriber.get()) == Event(channel, TEXT)

            await other.publish(channel, TEXT_BYTES)
            assert await within(subscriber.get()) == Event(channel, TEXT)


@pytest.mark.postgres
async def test_postgres(channel: str) -> None:
    channel = f'{channel} "%41"'
    url = os.getenv(
        "BROADCASTER_POSTGRES_URL", "postgres://postgres:postgres@localhost:5432/broadcaster"
    )
    seen: asyncio.Queue[tuple[object, ...]] = asyncio.Queue()
    other = await asyncpg.connect(url)
    try:
        await other.add_listener(channel, lambda *details: seen.put_nowait(details[2:]))
        async with Broadcast(url) as broadcast, broadcast.subscribe(channel) as subscriber:
            await broadcast.publish(channel, TEXT)
            assert await within(seen.get()) == (channel, TEXT)
            assert await within(subscriber.get()) == Event(channel, TEXT)

            await other.execute("SELECT pg_notify($1, $2)", channel, TEXT)
            assert await within(subscriber.get()) == Event(channel, TEXT)
    finally:
        await other.close()


@pytest.mark.kafka
async def test_kafka(channel: str) -> None:
    from aiokafka import AIOKafkaConsumer, AIOKafkaProducer  # noqa: PLC0415 - as above.

    url = os.getenv("BROADCASTER_KAFKA_URL", "kafka://localhost:9092")
    servers = url.removeprefix("kafka://")
    async with (
        Broadcast(url) as broadcast,
        broadcast.subscribe(channel) as subscriber,
        AIOKafkaConsumer(
            channel, bootstrap_servers=servers, auto_offset_reset="earliest"
        ) as listener,
        AIOKafkaProducer(bootstrap_servers=servers) as other,
    ):
        await broadcast.publish(channel, TEXT)
        seen = await within(listener.getone(), 20)
        assert (seen.topic, seen.key, seen.value, seen.headers) == (channel, None, TEXT_BYTES, ())
        assert await within(subscriber.get()) == Event(channel, TEXT)

        await other.send_and_wait(channel, TEXT_BYTES)
        assert await within(subscriber.get()) == Event(channel, TEXT)


@pytest.mark.pulsar
async def test_pulsar(channel: str) -> None:
    import pulsar  # noqa: PLC0415 - the driver has no wheel for every Python.

    url = os.getenv("BROADCASTER_PULSAR_URL", "pulsar://localhost:6650")
    client = await asyncio.to_thread(pulsar.Client, url)
    try:
        listener = await asyncio.to_thread(client.subscribe, channel, "other")
        other = await asyncio.to_thread(client.create_producer, channel)
        async with Broadcast(url) as broadcast, broadcast.subscribe(channel) as subscriber:
            await broadcast.publish(channel, TEXT)
            seen = await asyncio.to_thread(listener.receive, 5000)
            assert (seen.data(), seen.partition_key(), seen.properties()) == (TEXT_BYTES, "", {})
            assert await within(subscriber.get()) == Event(channel, TEXT)

            await asyncio.to_thread(other.send, TEXT_BYTES)
            assert await within(subscriber.get()) == Event(channel, TEXT)
    finally:
        await asyncio.to_thread(client.close)
