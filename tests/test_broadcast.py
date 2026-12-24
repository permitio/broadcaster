import logging
import os
from uuid import uuid4

import asyncpg
import pytest

from broadcaster import Broadcast, Event
from broadcaster._base import Unsubscribed
from tests.helpers import receive, within


def broker(name: str, default_url: str) -> pytest.ParameterSet:
    url = os.getenv(f"BROADCASTER_{name.upper()}_URL", default_url)
    marks = [pytest.mark.integration, getattr(pytest.mark, name)]
    return pytest.param(url, id=name, marks=marks)


every_backend = pytest.mark.parametrize(
    "url",
    [
        pytest.param("memory://", id="memory"),
        broker("redis", "redis://localhost:6379"),
        broker("postgres", "postgres://postgres:postgres@localhost:5432/broadcaster"),
        broker("kafka", "kafka://localhost:9092"),
        broker("pulsar", "pulsar://localhost:6650"),
    ],
)


@pytest.fixture
def channel() -> str:
    """A channel that nothing else on the broker uses."""
    return f"chatroom-{uuid4().hex}"


@every_backend
async def test_every_subscriber_gets_every_message_in_order(url: str, channel: str) -> None:
    messages = ["first", "", "third", "x" * 7000]
    async with (
        Broadcast(url) as broadcast,
        broadcast.subscribe(channel) as one,
        broadcast.subscribe(channel) as two,
    ):
        for message in messages:
            await broadcast.publish(channel, message)
        assert await receive(one, 4, 20) == messages
        assert await receive(two, 4) == messages


@every_backend
async def test_a_broadcast_works_again_after_a_disconnect_with_subscribers(
    url: str, channel: str, caplog: pytest.LogCaptureFixture
) -> None:
    broadcast = Broadcast(url)
    for message in ("one", "two"):
        await broadcast.connect()
        async with broadcast.subscribe(channel) as subscriber:
            await broadcast.publish(channel, message)
            assert await receive(subscriber, 1, 20) == [message]
            await within(broadcast.disconnect(), 20)
            with pytest.raises(Unsubscribed):
                await within(subscriber.get())
        async with Broadcast(url) as other:
            await other.publish(channel, "sent while nobody was connected")
    ours = [r for r in caplog.records if r.name.startswith("broadcaster")]
    assert [r.getMessage() for r in ours if r.levelno >= logging.WARNING] == []


@every_backend
async def test_no_log_holds_a_message_or_the_url(
    url: str, channel: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="broadcaster")
    async with Broadcast(url) as broadcast, broadcast.subscribe(channel) as subscriber:
        await broadcast.publish(channel, "example payload")
        assert await receive(subscriber, 1, 20) == ["example payload"]
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("broadcaster")]
    assert not [line for line in ours if "example payload" in line or url in line]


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
@pytest.mark.postgres
@pytest.mark.parametrize("scheme", ["postgres+psycopg", "postgresql+asyncpg"])
async def test_postgres_accepts_the_schemes_of_sqlalchemy(scheme: str, channel: str) -> None:
    url = os.getenv(
        "BROADCASTER_POSTGRES_URL", "postgres://postgres:postgres@localhost:5432/broadcaster"
    )
    async with (
        Broadcast(f"{scheme}://{url.partition('://')[2]}") as broadcast,
        broadcast.subscribe(channel) as subscriber,
    ):
        await broadcast.publish(channel, "hello")
        assert await receive(subscriber, 1) == ["hello"]


def test_kafka_uses_environment_for_credentials() -> None:
    with pytest.raises(ValueError, match=r"^Use KAFKA_PLAIN_USERNAME and KAFKA_PLAIN_PASSWORD"):
        Broadcast("kafka://user:example@localhost:9092")


@pytest.mark.integration
@pytest.mark.postgres
async def test_postgres_loss_during_unsubscribe(
    monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    async def lose_connection(connection: asyncpg.Connection, *_args: object) -> None:
        connection.terminate()
        raise asyncpg.ConnectionDoesNotExistError("lost connection during UNLISTEN")

    url = os.getenv(
        "BROADCASTER_POSTGRES_URL", "postgres://postgres:postgres@localhost:5432/broadcaster"
    )
    async with Broadcast(url) as broadcast:
        # Leaving the block must not raise: a lost connection listens to nothing.
        async with broadcast.subscribe(channel) as subscriber:
            monkeypatch.setattr(asyncpg.Connection, "remove_listener", lose_connection)
        with pytest.raises(Unsubscribed):
            await within(subscriber.get())
