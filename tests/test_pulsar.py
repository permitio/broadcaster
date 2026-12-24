"""The Pulsar backend, on a client the tests control."""

import asyncio
import logging
import queue

import pytest

from broadcaster import Broadcast, BroadcastDisconnected
from tests.helpers import receive, within

# The driver has no wheel for every Python the unit tests run on, so these tests run with
# the integration tests, and nothing here imports it at the top.
pytestmark = [pytest.mark.integration, pytest.mark.pulsar]

CONTENT = "message-content"


class FakeMessage:
    def __init__(self, content: bytes) -> None:
        self._content = content

    def data(self) -> bytes:
        return self._content


class FakeConsumer:
    """Like Pulsar's: receive() blocks its thread, and raises once the consumer is closed."""

    def __init__(self) -> None:
        self.incoming: queue.Queue[bytes | Exception] = queue.Queue()
        self.acknowledged = 0
        self.closed = False

    def receive(self) -> FakeMessage:
        item = self.incoming.get(timeout=10)
        if isinstance(item, Exception):
            raise item
        return FakeMessage(item)

    def acknowledge(self, _message: FakeMessage) -> None:
        self.acknowledged += 1

    def close(self) -> None:
        self.closed = True
        self.incoming.put(RuntimeError("AlreadyClosed"))


class FakeProducer:
    def __init__(self, consumer: FakeConsumer) -> None:
        self._consumer = consumer

    def send(self, content: bytes) -> None:
        self._consumer.incoming.put(content)

    def close(self) -> None:
        pass


class FakeClient:
    def __init__(self) -> None:
        self.consumers: dict[str, FakeConsumer] = {}
        self.closed = False

    def subscribe(self, channel: str, **_options: object) -> FakeConsumer:
        return self.consumers.setdefault(channel, FakeConsumer())

    def create_producer(self, channel: str) -> FakeProducer:
        return FakeProducer(self.consumers[channel])

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    client = FakeClient()
    monkeypatch.setattr("pulsar.Client", lambda _url: client)
    return client


async def test_a_receiver_that_fails_ends_every_subscriber(
    client: FakeClient, caplog: pytest.LogCaptureFixture
) -> None:
    error = RuntimeError(CONTENT)
    async with (
        Broadcast("pulsar://localhost") as broadcast,
        broadcast.subscribe("one") as one,
        broadcast.subscribe("two") as two,
    ):
        await broadcast.publish("one", "before")
        assert await receive(one, 1) == ["before"]
        client.consumers["one"].incoming.put(error)
        for subscriber in (one, two):
            with pytest.raises(BroadcastDisconnected) as raised:
                await within(subscriber.get())
            assert raised.value.__cause__ is error
    assert client.closed
    assert all(consumer.closed for consumer in client.consumers.values())
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1
    assert CONTENT not in caplog.text


async def test_a_message_that_is_not_text_is_skipped_for_good(client: FakeClient) -> None:
    async with (
        Broadcast("pulsar://localhost") as broadcast,
        broadcast.subscribe("one") as subscriber,
    ):
        client.consumers["one"].incoming.put(b"\xff")
        await broadcast.publish("one", "text")
        assert await receive(subscriber, 1) == ["text"]
    # An unacknowledged message would come again after every reconnect.
    assert client.consumers["one"].acknowledged == 2


async def test_leaving_a_channel_closes_its_consumer_quietly(
    client: FakeClient, caplog: pytest.LogCaptureFixture
) -> None:
    async with (
        Broadcast("pulsar://localhost") as broadcast,
        broadcast.subscribe("two") as staying,
    ):
        async with broadcast.subscribe("one"):
            pass
        assert client.consumers["one"].closed
        await broadcast.publish("two", "still here")
        assert await receive(staying, 1) == ["still here"]
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_a_failed_connect_is_left_to_the_caller(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(_url: str) -> None:
        raise RuntimeError("no broker")

    monkeypatch.setattr("pulsar.Client", refuse)
    with pytest.raises(RuntimeError, match="no broker"):
        await Broadcast("pulsar://localhost").connect()
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_concurrent_publishes_that_fail_raise_the_error_of_the_driver(
    client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_producer: FakeProducer, _content: bytes) -> None:
        raise RuntimeError("no broker")

    async with Broadcast("pulsar://localhost") as broadcast, broadcast.subscribe("one"):
        await broadcast.publish("one", "opens the producer")
        monkeypatch.setattr(FakeProducer, "send", fail)
        errors = await asyncio.gather(
            *(broadcast.publish("one", "lost") for _ in range(3)), return_exceptions=True
        )
    assert [str(error) for error in errors] == ["no broker"] * 3
    assert client.closed
