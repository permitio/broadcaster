import logging
import os
from uuid import uuid4

import asyncpg
import pytest

from broadcaster import Broadcast, Event
from broadcaster._base import Unsubscribed


def test_unsupported_backend() -> None:
    with pytest.raises(ValueError, match=r"Unsupported backend: 'unknown'.* redis, .* memory"):
        Broadcast("unknown://user:example@localhost")


async def test_memory() -> None:
    async with Broadcast("memory://") as broadcast:
        await broadcast.publish("chatroom", "before")
        async with broadcast.subscribe("chatroom") as first:
            async with broadcast.subscribe("chatroom") as second:
                await broadcast.publish("other", "unrelated")
                await broadcast.publish("chatroom", "hello")
                event = await first.get()
                assert event == await second.get() == Event("chatroom", "hello")
                assert repr(event) == "Event(channel='chatroom', message='hello')"
            await broadcast.publish("chatroom", "again")
            assert await first.get() == Event("chatroom", "again")
            assert [event async for event in second] == []
            with pytest.raises(Unsubscribed):
                await second.get()


async def test_unsubscribe_on_exception() -> None:
    async with Broadcast("memory://") as broadcast:
        subscriber = None
        with pytest.raises(RuntimeError, match="failure"):
            async with broadcast.subscribe("chatroom") as subscriber:
                raise RuntimeError("failure")
        assert subscriber is not None
        with pytest.raises(Unsubscribed):
            await subscriber.get()
        await broadcast.publish("chatroom", "missed")
        async with broadcast.subscribe("chatroom") as new:
            await broadcast.publish("chatroom", "present")
            assert await new.get() == Event("chatroom", "present")


@pytest.mark.integration
@pytest.mark.redis
async def test_redis() -> None:
    url = os.getenv("BROADCASTER_REDIS_URL", "redis://localhost:6379")
    async with Broadcast(url) as broadcast, broadcast.subscribe("chatroom") as subscriber:
        await broadcast.publish("chatroom", "hello")
        assert await subscriber.get() == Event("chatroom", "hello")


@pytest.mark.integration
@pytest.mark.pulsar
async def test_pulsar(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="broadcaster._backends.pulsar")
    url = os.getenv("BROADCASTER_PULSAR_URL", "pulsar://localhost:6650")
    async with Broadcast(url) as broadcast, broadcast.subscribe("chatroom") as subscriber:
        await broadcast.publish("chatroom", "example payload")
        assert await subscriber.get() == Event("chatroom", "example payload")
    assert "example payload" not in caplog.text
    assert url not in caplog.text


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.parametrize("scheme", ["postgres", "postgres+psycopg", "postgresql+asyncpg"])
async def test_postgres(monkeypatch: pytest.MonkeyPatch, scheme: str) -> None:
    url = os.getenv(
        "BROADCASTER_POSTGRES_URL", "postgres://postgres:postgres@localhost:5432/broadcaster"
    )
    monkeypatch.setenv("BROADCASTER_PG_MAX_POOL_SIZE", "2")
    async with (
        Broadcast(f"{scheme}://{url.partition('://')[2]}") as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        await broadcast.publish("chatroom", "hello")
        assert await subscriber.get() == Event("chatroom", "hello")


def test_kafka_uses_environment_for_credentials() -> None:
    with pytest.raises(ValueError, match=r"^Use KAFKA_PLAIN_USERNAME and KAFKA_PLAIN_PASSWORD"):
        Broadcast("kafka://user:example@localhost:9092")


@pytest.mark.integration
@pytest.mark.kafka
async def test_kafka() -> None:
    url = os.getenv("BROADCASTER_KAFKA_URL", "kafka://localhost:9092")
    channel = f"chatroom-{uuid4().hex}"
    async with Broadcast(url) as broadcast, broadcast.subscribe(channel) as subscriber:
        await broadcast.publish(channel, "hello")
        assert await subscriber.get() == Event(channel, "hello")

        other = f"{channel}-other"
        async with broadcast.subscribe(other) as second:
            await broadcast.publish(other, "another topic")
            assert await second.get() == Event(other, "another topic")
        await broadcast.publish(channel, "still subscribed")
        assert await subscriber.get() == Event(channel, "still subscribed")


@pytest.mark.integration
@pytest.mark.postgres
async def test_postgres_loss_during_unsubscribe(monkeypatch: pytest.MonkeyPatch) -> None:
    async def lose_connection(connection: asyncpg.Connection, *_args: object) -> None:
        connection.terminate()
        raise asyncpg.ConnectionDoesNotExistError("lost connection during UNLISTEN")

    url = os.getenv(
        "BROADCASTER_POSTGRES_URL", "postgres://postgres:postgres@localhost:5432/broadcaster"
    )
    async with Broadcast(url) as broadcast:
        monkeypatch.setattr(asyncpg.Connection, "remove_listener", lose_connection)
        with pytest.raises(RuntimeError, match="application error"):
            async with broadcast.subscribe("chatroom"):
                raise RuntimeError("application error")
