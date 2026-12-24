"""The Pulsar backend, on a client the tests control and against a real broker."""

import asyncio
import logging
import os
import queue
import socket
import stat
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from broadcaster import Broadcast, BroadcastDisconnected
from tests.helpers import receive, within

# The driver has no wheel for every Python the unit tests run on, so these tests run with
# the integration tests, and nothing here imports it at the top.
pytestmark = [pytest.mark.integration, pytest.mark.pulsar]

CONTENT = "message-content"
PULSAR_URL = os.getenv("BROADCASTER_PULSAR_URL", "pulsar://localhost:6650")


class FakeMessage:
    def __init__(self, content: bytes) -> None:
        self._content = content

    def data(self) -> bytes:
        return self._content

    def message_id(self) -> str:
        return f"id of {self._content.decode()}"


class FakeReader:
    """Like Pulsar's: read_next() blocks its thread, and raises once the reader is closed."""

    def __init__(self) -> None:
        self.incoming: queue.Queue[bytes | Exception] = queue.Queue()
        self.closed = False

    def has_message_available(self) -> bool:
        return not self.incoming.empty()

    def read_next(self, timeout_millis: int = 10_000) -> FakeMessage:
        item = self.incoming.get(timeout=timeout_millis / 1000)
        if isinstance(item, Exception):
            raise item
        return FakeMessage(item)

    def close(self) -> None:
        self.closed = True
        self.incoming.put(RuntimeError("AlreadyClosed"))


class FakeProducer:
    def __init__(self, reader: FakeReader) -> None:
        self._reader = reader
        self.closed = False

    def send_async(self, content: bytes, callback: Callable[[object, object], None]) -> None:
        import pulsar  # noqa: PLC0415

        self._reader.incoming.put(content)
        callback(pulsar.Result.Ok, None)

    def close(self) -> None:
        self.closed = True


class FakeClient:
    def __init__(self) -> None:
        self.readers: dict[str, FakeReader] = {}
        # What a reader that starts at the last message of a topic receives.
        self.last_messages: list[bytes | Exception] = []
        self.lookups: list[FakeReader] = []
        self.starts: list[object] = []
        self.partitions = 0
        self.producers: list[FakeProducer] = []
        self.closed = False
        # The broker answers while this is set.
        self.answering = threading.Event()
        self.answering.set()

    def get_topic_partitions(self, channel: str) -> list[str]:
        self.answering.wait(timeout=10)
        topic = f"persistent://public/default/{channel}"
        return [f"{topic}-partition-{number}" for number in range(self.partitions)] or [topic]

    def create_reader(
        self, channel: str, start: object, *, start_message_id_inclusive: bool = False
    ) -> FakeReader:
        self.answering.wait(timeout=10)
        if start_message_id_inclusive:
            self.lookups.append(FakeReader())
            for message in self.last_messages:
                self.lookups[-1].incoming.put(message)
            return self.lookups[-1]
        self.starts.append(start)
        return self.readers.setdefault(channel, FakeReader())

    def create_producer(self, channel: str, **_options: object) -> FakeProducer:
        self.answering.wait(timeout=10)
        if self.closed:
            raise RuntimeError("AlreadyClosed")
        producer = FakeProducer(self.readers.setdefault(channel, FakeReader()))
        self.producers.append(producer)
        return producer

    def close(self) -> None:
        self.closed = True
        self.answering.set()

    def shutdown(self) -> None:
        self.close()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    client = FakeClient()
    monkeypatch.setattr("broadcaster._backends.pulsar.pulsar.Client", lambda _url: client)
    return client


async def test_a_cleanup_that_fails_is_logged_by_its_type_only(
    client: FakeClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail() -> None:
        raise RuntimeError(CONTENT)

    broadcast = Broadcast("pulsar://localhost")
    await broadcast.connect()
    await broadcast.publish("chatroom", "hello")
    monkeypatch.setattr(client.producers[0], "close", fail)
    await within(broadcast.disconnect())
    assert client.closed
    assert "Pulsar cleanup failed (RuntimeError)" in caplog.text
    assert CONTENT not in caplog.text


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
        client.readers["one"].incoming.put(error)
        for subscriber in (one, two):
            with pytest.raises(BroadcastDisconnected) as raised:
                await within(subscriber.get())
            assert raised.value.__cause__ is error
    assert client.closed
    assert all(reader.closed for reader in client.readers.values())
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1
    assert CONTENT not in caplog.text


async def test_a_message_that_is_not_text_is_skipped(client: FakeClient) -> None:
    async with (
        Broadcast("pulsar://localhost") as broadcast,
        broadcast.subscribe("one") as subscriber,
    ):
        client.readers["one"].incoming.put(b"\xff")
        await broadcast.publish("one", "text")
        assert await receive(subscriber, 1) == ["text"]


async def test_a_reader_starts_after_the_last_message_of_its_topic(client: FakeClient) -> None:
    # A reader at "latest" that reconnects before its first message skips what came meanwhile.
    client.last_messages = [b"last"]
    async with Broadcast("pulsar://localhost") as broadcast, broadcast.subscribe("one"):
        assert client.starts == ["id of last"]
        assert [reader.closed for reader in client.lookups] == [True]


async def test_a_reader_of_a_partitioned_topic_starts_at_latest(client: FakeClient) -> None:
    import pulsar  # noqa: PLC0415

    client.partitions = 2
    async with Broadcast("pulsar://localhost") as broadcast, broadcast.subscribe("one"):
        assert client.starts == [pulsar.MessageId.latest]
        assert not client.lookups


async def test_a_topic_whose_last_message_does_not_arrive_is_read_from_its_end(
    client: FakeClient,
) -> None:
    import pulsar  # noqa: PLC0415

    client.last_messages = [pulsar.Timeout("Pulsar error: TimeOut")]
    async with Broadcast("pulsar://localhost") as broadcast, broadcast.subscribe("one"):
        assert client.starts == [pulsar.MessageId.latest]
        assert [reader.closed for reader in client.lookups] == [True]


async def test_a_failed_subscribe_closes_what_it_opened(client: FakeClient) -> None:
    client.last_messages = [RuntimeError("Disconnected")]
    async with Broadcast("pulsar://localhost") as broadcast:
        with pytest.raises(RuntimeError, match="Disconnected"):
            async with broadcast.subscribe("one"):
                pass
    assert not client.readers
    assert [reader.closed for reader in client.lookups] == [True]


async def test_leaving_a_channel_closes_its_reader_quietly(
    client: FakeClient, caplog: pytest.LogCaptureFixture
) -> None:
    async with (
        Broadcast("pulsar://localhost") as broadcast,
        broadcast.subscribe("two") as staying,
    ):
        async with broadcast.subscribe("one"):
            pass
        assert client.readers["one"].closed
        await broadcast.publish("two", "still here")
        assert await receive(staying, 1) == ["still here"]
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_an_event_loop_that_ends_without_a_disconnect_leaves_no_thread_waiting(
    client: FakeClient, caplog: pytest.LogCaptureFixture
) -> None:
    broadcast = Broadcast("pulsar://localhost")
    subscription = broadcast.subscribe("one")

    async def run() -> None:
        await broadcast.connect()
        await subscription.__aenter__()
        await broadcast.publish("one", "so that the reader waits for the next one")
        await asyncio.sleep(0.05)

    asyncio.run(run())
    # Only this ends the read_next() of its thread, which Python waits for when it exits.
    assert client.readers["one"].closed
    asyncio.run(broadcast.disconnect())
    assert client.closed
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_a_failed_publish_does_not_wait_for_the_producer_to_close(
    client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    closing = threading.Event()
    may_close = threading.Event()

    def time_out(_producer: FakeProducer, _content: bytes, _callback: object) -> None:
        raise RuntimeError("TimeOut")

    def close(producer: FakeProducer) -> None:
        closing.set()
        producer.closed = may_close.wait(timeout=10)

    monkeypatch.setattr(FakeProducer, "send_async", time_out)
    monkeypatch.setattr(FakeProducer, "close", close)
    async with Broadcast("pulsar://localhost") as broadcast:
        try:
            with pytest.raises(RuntimeError, match="TimeOut"):
                await within(broadcast.publish("one", "lost"), 2)
            assert await asyncio.to_thread(closing.wait, 5)
        finally:
            may_close.set()
    assert client.producers[0].closed


async def test_a_failed_connect_is_left_to_the_caller(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(_url: str) -> None:
        raise RuntimeError("no broker")

    monkeypatch.setattr("broadcaster._backends.pulsar.pulsar.Client", refuse)
    with pytest.raises(RuntimeError, match="no broker"):
        await Broadcast("pulsar://localhost").connect()
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_concurrent_publishes_that_fail_raise_the_error_of_the_driver(
    client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pulsar  # noqa: PLC0415

    def fail(
        _producer: FakeProducer, _content: bytes, callback: Callable[[object, object], None]
    ) -> None:
        callback(pulsar.Result.ConnectError, None)

    async with Broadcast("pulsar://localhost") as broadcast, broadcast.subscribe("one"):
        await broadcast.publish("one", "opens the producer")
        monkeypatch.setattr(FakeProducer, "send_async", fail)
        errors = await asyncio.gather(
            *(broadcast.publish("one", "lost") for _ in range(3)), return_exceptions=True
        )
    assert [type(error) for error in errors] == [pulsar.ConnectError] * 3
    assert client.closed


# --- calls at the same time ----------------------------------------------------------


async def test_more_channels_than_the_event_loop_has_threads(client: FakeClient) -> None:
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=2))
    channels = [f"channel-{number}" for number in range(5)]

    async def round_trip(channel: str) -> list[str]:
        async with broadcast.subscribe(channel) as subscriber:
            await all_subscribed.wait()
            await broadcast.publish(channel, channel)
            return await receive(subscriber, 1)

    all_subscribed = asyncio.Barrier(len(channels))
    async with Broadcast("pulsar://localhost") as broadcast:
        received = await within(asyncio.gather(*map(round_trip, channels)))
    assert received == [[channel] for channel in channels]
    assert client.closed


async def test_first_publishes_at_the_same_time_share_one_producer(client: FakeClient) -> None:
    async with (
        Broadcast("pulsar://localhost") as broadcast,
        broadcast.subscribe("one") as subscriber,
    ):
        client.answering.clear()
        asyncio.get_running_loop().call_later(0.05, client.answering.set)
        await asyncio.gather(*(broadcast.publish("one", str(number)) for number in range(5)))
        assert sorted(await receive(subscriber, 5)) == ["0", "1", "2", "3", "4"]
    assert [producer.closed for producer in client.producers] == [True]


async def test_a_cancelled_first_publish_leaves_its_producer_for_the_next(
    client: FakeClient,
) -> None:
    async with Broadcast("pulsar://localhost") as broadcast:
        client.answering.clear()
        publishing = asyncio.create_task(broadcast.publish("one", "cancelled"))
        await asyncio.sleep(0.05)
        publishing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await within(publishing)
        client.answering.set()
        await within(broadcast.publish("one", "next"))
    assert [producer.closed for producer in client.producers] == [True]


async def test_a_producer_that_cannot_be_created_is_tried_again(
    client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_channel: str, **_options: object) -> None:
        raise RuntimeError("no such topic")

    async with (
        Broadcast("pulsar://localhost") as broadcast,
        broadcast.subscribe("one") as subscriber,
    ):
        with monkeypatch.context() as patch:
            patch.setattr(client, "create_producer", refuse)
            publishing = [broadcast.publish("one", "lost") for _ in range(2)]
            results = await asyncio.gather(*publishing, return_exceptions=True)
            assert [str(result) for result in results] == ["no such topic"] * 2
        await broadcast.publish("one", "again")
        assert await receive(subscriber, 1) == ["again"]


async def test_a_cancelled_subscribe_closes_its_reader(client: FakeClient) -> None:
    async def subscribe() -> None:
        async with broadcast.subscribe("one"):
            pass

    async with Broadcast("pulsar://localhost") as broadcast:
        client.answering.clear()
        subscribing = asyncio.create_task(subscribe())
        await asyncio.sleep(0.05)
        subscribing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await within(subscribing)
        client.answering.set()
        async with asyncio.timeout(5):
            # A reader left open would go on receiving.
            while "one" not in client.readers or not client.readers["one"].closed:  # noqa: ASYNC110
                await asyncio.sleep(0.01)


async def test_disconnect_lets_the_broker_answer_a_subscribe_in_progress(
    client: FakeClient, caplog: pytest.LogCaptureFixture
) -> None:
    broadcast = Broadcast("pulsar://localhost")

    async def subscribe() -> None:
        async with broadcast.subscribe("one"):
            pass

    await broadcast.connect()
    client.answering.clear()
    subscribing = asyncio.create_task(subscribe())
    await asyncio.sleep(0.05)
    disconnecting = asyncio.create_task(broadcast.disconnect())
    await asyncio.sleep(0.05)
    # Closed now, the driver would never return from its subscribe().
    closed_early = client.closed
    client.answering.set()
    await within(disconnecting)
    assert not closed_early
    assert client.readers["one"].closed
    assert client.closed
    with pytest.raises(BroadcastDisconnected):
        await within(subscribing)
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.fixture
def short_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """For disconnects that wait in vain for the broker to answer."""
    monkeypatch.setattr("broadcaster._backends.pulsar.CLOSE_GRACE_SECONDS", 0.2)


@pytest.mark.usefixtures("short_grace")
async def test_disconnect_ends_a_first_publish_that_the_driver_never_answers(
    client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    answering = threading.Event()

    def never_return(_channel: str, **_options: object) -> None:
        answering.wait(timeout=10)

    monkeypatch.setattr(client, "create_producer", never_return)
    broadcast = Broadcast("pulsar://localhost")
    await broadcast.connect()
    publishing = asyncio.create_task(broadcast.publish("one", "lost"))
    await asyncio.sleep(0.05)
    try:
        await within(broadcast.disconnect())
        with pytest.raises(BroadcastDisconnected):
            await within(publishing)
    finally:
        answering.set()
    assert client.closed


@pytest.mark.usefixtures("short_grace")
async def test_disconnect_does_not_wait_long_for_a_subscribe(client: FakeClient) -> None:
    broadcast = Broadcast("pulsar://localhost")

    async def subscribe() -> None:
        async with broadcast.subscribe("one"):
            pass

    await broadcast.connect()
    client.answering.clear()
    subscribing = asyncio.create_task(subscribe())
    await asyncio.sleep(0.05)
    await within(broadcast.disconnect())
    assert client.closed
    with pytest.raises(BroadcastDisconnected):
        await within(subscribing)


@pytest.mark.usefixtures("short_grace")
async def test_disconnect_does_not_wait_for_each_reader_that_a_silent_broker_holds(
    client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def close(reader: FakeReader) -> None:
        client.answering.wait(timeout=10)
        reader.incoming.put(RuntimeError("AlreadyClosed"))

    def wait_for_the_broker() -> None:
        raise AssertionError("close() of the client waits for the broker")

    monkeypatch.setattr(FakeReader, "close", close)
    broadcast = Broadcast("pulsar://localhost")
    await broadcast.connect()
    async with broadcast.subscribe("one") as one, broadcast.subscribe("two") as two:
        client.answering.clear()
        monkeypatch.setattr(client, "shutdown", client.close)
        monkeypatch.setattr(client, "close", wait_for_the_broker)
        await within(broadcast.disconnect(), 1)
        assert await receive(one, 0) == await receive(two, 0) == []
    assert client.closed


async def test_a_cancelled_first_publish_that_fails_does_not_fail_the_next(
    client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_channel: str, **_options: object) -> None:
        client.answering.wait(timeout=10)
        raise RuntimeError("no such topic")

    async with Broadcast("pulsar://localhost") as broadcast:
        client.answering.clear()
        with monkeypatch.context() as patch:
            patch.setattr(client, "create_producer", refuse)
            publishing = asyncio.create_task(broadcast.publish("one", "cancelled"))
            await asyncio.sleep(0.05)
        publishing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await within(publishing)
        client.answering.set()
        await asyncio.sleep(0.05)
        await within(broadcast.publish("one", "next"))


@pytest.mark.usefixtures("short_grace")
async def test_disconnect_ends_a_publish_that_waits_for_the_broker(client: FakeClient) -> None:
    broadcast = Broadcast("pulsar://localhost")
    await broadcast.connect()
    await broadcast.publish("one", "sent")
    client.answering.clear()
    publishing = [asyncio.create_task(broadcast.publish("two", "late")) for _ in range(2)]
    await asyncio.sleep(0.05)
    publishing[0].cancel()
    await within(broadcast.disconnect())
    with pytest.raises(BroadcastDisconnected):
        await within(publishing[1])
    assert client.closed
    assert [producer.closed for producer in client.producers] == [True]


async def test_disconnect_ends_a_publish_that_is_never_answered(
    client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pulsar's client loses answers when it is closed at that moment.
    monkeypatch.setattr(FakeProducer, "send_async", lambda *_: None)
    broadcast = Broadcast("pulsar://localhost")
    await broadcast.connect()
    publishing = asyncio.create_task(broadcast.publish("one", "lost"))
    await asyncio.sleep(0.05)
    await within(broadcast.disconnect())
    with pytest.raises(BroadcastDisconnected):
        await within(publishing)
    assert client.closed


@pytest.mark.parametrize("refused_in_the_call", [True, False])
async def test_the_messages_before_one_that_pulsar_refuses_are_counted(
    client: FakeClient, monkeypatch: pytest.MonkeyPatch, *, refused_in_the_call: bool
) -> None:
    import pulsar  # noqa: PLC0415

    sent: list[bytes] = []

    def send_async(
        _producer: FakeProducer, content: bytes, callback: Callable[[object, object], None]
    ) -> None:
        sent.append(content)
        result = pulsar.Result.MessageTooBig if content == b"big" else pulsar.Result.Ok
        if refused_in_the_call:
            callback(result, None)
        else:
            threading.Timer(0.05, callback, (result, None)).start()

    monkeypatch.setattr(FakeProducer, "send_async", send_async)
    async with Broadcast("pulsar://localhost") as broadcast:
        assert await within(broadcast.publish_some("one", ["1", "2", "big", "3"])) == 2
        assert sent == [b"1", b"2", b"big"] + [b"3"] * (not refused_in_the_call)
        with pytest.raises(pulsar.MessageTooBig):
            await within(broadcast.publish_some("one", ["big", "3"]))
    assert client.closed


# --- against a real broker -------------------------------------------------------------


async def test_every_broadcast_gets_every_message() -> None:
    channel = f"chatroom-{uuid4().hex}"
    messages = [str(number) for number in range(20)]
    async with (
        Broadcast(PULSAR_URL) as one,
        Broadcast(PULSAR_URL) as other,
        one.subscribe(channel) as subscriber,
        other.subscribe(channel) as other_subscriber,
    ):
        for message in messages:
            await one.publish(channel, message)
        assert await receive(subscriber, 20) == messages
        assert await receive(other_subscriber, 20) == messages


async def test_a_subscriber_gets_only_what_is_published_from_then_on() -> None:
    channel = f"chatroom-{uuid4().hex}"
    async with Broadcast(PULSAR_URL) as broadcast:
        for message in ("first", "second"):
            await broadcast.publish(channel, "nobody listens")
            async with broadcast.subscribe(channel) as subscriber:
                await broadcast.publish(channel, message)
                assert await receive(subscriber, 1) == [message]


def _connections_to_pulsar() -> set[int]:
    """The file descriptors of this process that are connected to the broker."""
    port = urlsplit(PULSAR_URL).port or 6650
    connected = set()
    for descriptor in [int(entry.name) for entry in Path("/dev/fd").iterdir()]:
        try:
            if not stat.S_ISSOCK(os.fstat(descriptor).st_mode):
                continue
            with socket.socket(fileno=os.dup(descriptor)) as sock:
                if sock.family != socket.AF_UNIX and sock.getpeername()[1] == port:
                    connected.add(descriptor)
        except OSError:  # closed meanwhile, or not connected
            continue
    return connected


def _cut(connections: set[int]) -> None:
    for connection in connections:
        with socket.socket(fileno=os.dup(connection)) as sock:
            sock.shutdown(socket.SHUT_RDWR)


@pytest.mark.parametrize("older", [0, 2])
async def test_a_connection_lost_before_the_first_message_loses_nothing(older: int) -> None:
    channel = f"chatroom-{uuid4().hex}"
    messages = [str(number) for number in range(20)]
    async with Broadcast(PULSAR_URL) as publisher:
        for _ in range(older):
            await publisher.publish(channel, "before the subscribe")
        others = _connections_to_pulsar()
        async with (
            Broadcast(PULSAR_URL) as broadcast,
            broadcast.subscribe(channel) as subscriber,
        ):
            connections = _connections_to_pulsar() - others
            assert connections
            _cut(connections)
            # The client connects again after 0.1 seconds.
            for message in messages:
                await publisher.publish(channel, message)
            assert await receive(subscriber, 20, 10) == messages


async def test_topics_without_message_ids_are_read_from_their_end() -> None:
    channel = f"non-persistent://public/default/chatroom-{uuid4().hex}"
    async with (
        Broadcast(PULSAR_URL) as broadcast,
        broadcast.subscribe(channel) as subscriber,
    ):
        await broadcast.publish(channel, "hello")
        assert await receive(subscriber, 1) == ["hello"]
