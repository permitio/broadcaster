"""publish_some(): what arrives, in which order, and what the returned count says."""

import asyncio
import os
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from uuid import uuid4

import asyncpg
import pytest
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from aiokafka.errors import MessageSizeTooLargeError
from asyncpg.connection import LoggedQuery
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from broadcaster import Broadcast, BroadcastDisconnected
from broadcaster._backends.base import BroadcastBackend, override
from broadcaster._backends.kafka import KafkaBackend
from broadcaster._backends.postgres import PostgresBackend
from tests.helpers import receive, within

POSTGRES_URL = os.getenv(
    "BROADCASTER_POSTGRES_URL", "postgres://postgres:postgres@localhost:5432/broadcaster"
)
REDIS_URL = os.getenv("BROADCASTER_REDIS_URL", "redis://localhost:6379")
KAFKA_URL = os.getenv("BROADCASTER_KAFKA_URL", "kafka://localhost:9092")
PULSAR_URL = os.getenv("BROADCASTER_PULSAR_URL", "pulsar://localhost:6650")

every_url = pytest.mark.parametrize(
    "url",
    [
        "memory://",
        pytest.param(POSTGRES_URL, marks=[pytest.mark.integration, pytest.mark.postgres]),
        pytest.param(REDIS_URL, marks=[pytest.mark.integration, pytest.mark.redis]),
        pytest.param(KAFKA_URL, marks=[pytest.mark.integration, pytest.mark.kafka]),
        pytest.param(PULSAR_URL, marks=[pytest.mark.integration, pytest.mark.pulsar]),
    ],
    ids=["memory", "postgres", "redis", "kafka", "pulsar"],
)


@pytest.fixture
def channel() -> str:
    return f"many-{uuid4().hex}"


async def publish_all(bus: Broadcast, channel: str, messages: Sequence[str]) -> list[int]:
    """Publish everything the way a caller does, and return the counts."""
    counts = []
    while messages:
        counts.append(await bus.publish_some(channel, messages))
        assert 1 <= counts[-1] <= len(messages)
        messages = messages[counts[-1] :]
    return counts


# --- the same on every backend ---------------------------------------------------


@every_url
async def test_every_message_arrives_once_and_in_order(url: str, channel: str) -> None:
    messages = [f"{number} é\n'\"\\" for number in range(2500)]
    async with Broadcast(url) as bus, bus.subscribe(channel) as subscriber:
        await bus.publish(channel, "before")
        assert await within(publish_all(bus, channel, messages), 20) == [1000, 1000, 500]
        await bus.publish(channel, "after")
        assert await receive(subscriber, 2502, 20) == ["before", *messages, "after"]


@every_url
async def test_equal_messages_all_arrive(url: str, channel: str) -> None:
    messages = ["a", "a", "b", "a", "b", "b", "", ""]
    async with Broadcast(url) as bus, bus.subscribe(channel) as subscriber:
        await publish_all(bus, channel, messages)
        await bus.publish(channel, "after")
        assert await receive(subscriber, 9, 20) == [*messages, "after"]


@every_url
async def test_calls_at_the_same_time_keep_their_own_order(url: str, channel: str) -> None:
    async with Broadcast(url) as bus, bus.subscribe(channel) as subscriber:
        # So that Kafka knows the topic, and the calls really are at the same time.
        await bus.publish(channel, "first")
        await receive(subscriber, 1, 20)
        await asyncio.gather(
            *(publish_all(bus, channel, [f"{call} {n}" for n in range(300)]) for call in "abc"),
            *(bus.publish(channel, f"single {n}") for n in range(20)),
        )
        received = await receive(subscriber, 920, 20)
    for call in "abc":
        assert [m for m in received if m.startswith(call)] == [f"{call} {n}" for n in range(300)]
    assert len([m for m in received if m.startswith("single")]) == 20


@every_url
async def test_one_call_sends_at_most_a_mebibyte(url: str, channel: str) -> None:
    messages = [f"{number}" + "x" * 7000 for number in range(300)]
    async with Broadcast(url) as bus, bus.subscribe(channel) as subscriber:
        assert await within(publish_all(bus, channel, messages), 20) == [149, 149, 2]
        assert await receive(subscriber, 300, 20) == messages


async def test_nothing_to_send_does_nothing() -> None:
    assert await Broadcast("memory://").publish_some("chatroom", []) == 0


async def test_one_text_is_not_a_sequence_of_messages() -> None:
    async with Broadcast("memory://") as bus:
        with pytest.raises(TypeError, match=r"use publish\(\) for one"):
            await bus.publish_some("chatroom", "hello")


@pytest.mark.parametrize("messages", [["1"], ["1", "2"]])
async def test_publishing_without_a_connection_is_refused(messages: list[str]) -> None:
    with pytest.raises(BroadcastDisconnected, match="not connected"):
        await Broadcast("memory://").publish_some("chatroom", messages)


async def test_a_custom_backend_sends_one_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    async with Broadcast("memory://") as bus, bus.subscribe("chatroom") as subscriber:
        monkeypatch.setattr(type(bus._backend), "publish_some", BroadcastBackend.publish_some)
        assert await publish_all(bus, "chatroom", ["1", "2", "3"]) == [1, 1, 1]
        assert await receive(subscriber, 3) == ["1", "2", "3"]


class LoudBroadcast(Broadcast):
    @override
    async def publish(self, channel: str, message: str) -> None:
        await super().publish(channel, message.upper())


async def test_a_publish_that_a_subclass_overrides_sees_every_message() -> None:
    async with LoudBroadcast("memory://") as bus, bus.subscribe("chatroom") as subscriber:
        assert await publish_all(bus, "chatroom", ["a", "b"]) == [1, 1]
        assert await receive(subscriber, 2) == ["A", "B"]


async def test_a_publish_that_is_replaced_on_the_object_sees_every_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with Broadcast("memory://") as bus:
        seen: list[str] = []

        async def publish(_channel: str, message: str) -> None:
            seen.append(message)

        monkeypatch.setattr(bus, "publish", publish)
        assert await publish_all(bus, "chatroom", ["a", "b"]) == [1, 1]
    assert seen == ["a", "b"]


# --- a message that the broker does not take ---------------------------------------


@pytest.mark.integration
@pytest.mark.parametrize(
    ("url", "bad", "error"),
    [
        pytest.param(url, bad, error, marks=mark, id=name)
        for url, bad, error, mark, name in [
            (
                POSTGRES_URL,
                "é" * 4000,
                asyncpg.InvalidParameterValueError,
                pytest.mark.postgres,
                "postgres-long",
            ),
            (
                POSTGRES_URL,
                "a\0b",
                asyncpg.CharacterNotInRepertoireError,
                pytest.mark.postgres,
                "postgres-zero-byte",
            ),
            (POSTGRES_URL, "\ud800", asyncpg.DataError, pytest.mark.postgres, "postgres-surrogate"),
            (REDIS_URL, "\ud800", UnicodeEncodeError, pytest.mark.redis, "redis-surrogate"),
            (KAFKA_URL, "\ud800", UnicodeEncodeError, pytest.mark.kafka, "kafka-surrogate"),
            (PULSAR_URL, "\ud800", UnicodeEncodeError, pytest.mark.pulsar, "pulsar-surrogate"),
            (
                KAFKA_URL,
                "x" * 1024 * 1024,
                MessageSizeTooLargeError,
                pytest.mark.kafka,
                "kafka-long",
            ),
        ]
    ],
)
async def test_a_message_the_broker_cannot_take_is_left_for_a_call_of_its_own(
    url: str, channel: str, bad: str, error: type[Exception]
) -> None:
    async with Broadcast(url) as bus, bus.subscribe(channel) as subscriber:
        with pytest.raises(error):
            await bus.publish(channel, bad)
        assert await bus.publish_some(channel, ["1", "2", bad, "3"]) == 2
        with pytest.raises(error):
            await bus.publish_some(channel, [bad, "3"])
        assert await bus.publish_some(channel, ["3", "4"]) == 2
        assert await receive(subscriber, 4, 20) == ["1", "2", "3", "4"]


@pytest.mark.integration
@pytest.mark.postgres
async def test_postgres_takes_the_longest_message(channel: str) -> None:
    messages = ["x" * 7999, "é" * 3999]
    async with Broadcast(POSTGRES_URL) as bus, bus.subscribe(channel) as subscriber:
        assert await bus.publish_some(channel, messages) == 2
        assert await receive(subscriber, 2) == messages


# --- Postgres ----------------------------------------------------------------------


@asynccontextmanager
async def _recorded_statements(bus: Broadcast) -> AsyncGenerator[list[str]]:
    assert isinstance(bus._backend, PostgresBackend)
    assert bus._backend._conn is not None
    statements: list[str] = []

    def record(query: LoggedQuery) -> None:
        statements.append(query.query)

    with bus._backend._conn.query_logger(record):
        yield statements


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.parametrize(
    ("messages", "count"),
    [
        ([str(n) for n in range(1000)], 1000),
        ([str(n) for n in range(1001)], 1000),
        (["a", "b", "a", "b"], 2),
        (["a", "a", "a"], 1),
    ],
    ids=["1000", "1001", "repeated", "equal"],
)
async def test_postgres_sends_different_messages_in_one_statement(
    channel: str, messages: list[str], count: int
) -> None:
    async with Broadcast(POSTGRES_URL) as bus, _recorded_statements(bus) as statements:
        assert await bus.publish_some(channel, messages) == count
        await asyncio.sleep(0)  # asyncpg calls the logger in the next turn
        assert len(statements) == 1


# --- Redis, against a server that the test scripts ----------------------------------


class ScriptedRedis:
    """Answers PUBLISH with the next reply of its script, and closes where that says None."""

    def __init__(self, replies: Sequence[bytes | None]) -> None:
        self.received: list[list[str]] = []
        self._replies = iter(replies)
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.url = f"redis://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def close(self) -> None:
        self._server.close()
        for writer in self._writers:
            writer.transport.abort()
        await asyncio.sleep(0)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        published: list[str] = []
        self.received.append(published)
        while line := await reader.readline():
            command = []
            for _ in range(int(line[1:])):
                size = int((await reader.readline())[1:])
                command.append((await reader.readexactly(size + 2))[:-2].decode())
            if command[0] != "PUBLISH":
                writer.write(b"+OK\r\n")
                continue
            published.append(command[2])
            reply = next(self._replies)
            if reply is None:
                writer.close()
                return
            writer.write(reply)


@asynccontextmanager
async def scripted_redis(*replies: bytes | None) -> AsyncGenerator[ScriptedRedis]:
    server = ScriptedRedis(replies)
    await server.start()
    try:
        yield server
    finally:
        await server.close()


OK = b":1\r\n"


async def test_redis_that_breaks_before_its_first_reply_gets_all_again() -> None:
    async with scripted_redis(None, OK, OK) as server, Broadcast(server.url) as bus:
        assert await within(bus.publish_some("chatroom", ["1", "2"])) == 2
        assert server.received == [["1"], ["1", "2"]]


async def test_redis_that_breaks_later_leaves_the_rest_to_the_caller() -> None:
    async with scripted_redis(OK, OK, None, OK, OK) as server, Broadcast(server.url) as bus:
        messages = ["1", "2", "3", "4"]
        assert await within(publish_all(bus, "chatroom", messages)) == [2, 2]
        assert server.received == [["1", "2", "3"], ["3", "4"]]


async def test_redis_that_breaks_twice_is_not_tried_a_third_time() -> None:
    async with scripted_redis(None, None, OK) as server, Broadcast(server.url) as bus:
        with pytest.raises(RedisConnectionError):
            await within(bus.publish_some("chatroom", ["1", "2"]))
        assert server.received == [["1"], ["1"]]


async def test_a_refusal_by_redis_leaves_the_replies_in_step() -> None:
    refusal = b"-NOPERM no access\r\n"
    replies = (OK, refusal, OK, refusal, OK, OK, refusal)
    async with scripted_redis(*replies) as server, Broadcast(server.url) as bus:
        assert await within(bus.publish_some("chatroom", ["1", "2", "3"])) == 1
        with pytest.raises(ResponseError):
            await within(bus.publish_some("chatroom", ["2", "3"]))
        await within(bus.publish("chatroom", "4"))
        with pytest.raises(ResponseError):
            await within(bus.publish("chatroom", "5"))
        assert server.received == [["1", "2", "3", "2", "3", "4", "5"]]


async def test_redis_that_stops_answering_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("broadcaster._backends.redis.PUBLISH_TIMEOUT_SECONDS", 0.2)
    async with scripted_redis(b"", b"", OK) as server, Broadcast(server.url) as bus:
        with pytest.raises(RedisTimeoutError, match="complete a PUBLISH within"):
            await within(bus.publish_some("chatroom", ["1", "2"]))
        # On a new connection, so that a late reply answers nothing else.
        await within(bus.publish("chatroom", "3"))
        assert server.received == [["1", "2"], ["3"]]


async def test_redis_that_stops_answering_later_counts_what_it_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("broadcaster._backends.redis.PUBLISH_TIMEOUT_SECONDS", 0.2)
    async with scripted_redis(OK, b"", b"") as server, Broadcast(server.url) as bus:
        assert await within(bus.publish_some("chatroom", ["1", "2", "3"])) == 1


async def test_a_cancelled_call_leaves_redis_usable() -> None:
    async with scripted_redis(OK, b"", OK + OK) as server, Broadcast(server.url) as bus:
        publishing = asyncio.create_task(bus.publish_some("chatroom", ["1", "2"]))
        for _ in range(500):
            if server.received == [["1", "2"]]:
                break
            await asyncio.sleep(0.01)
        publishing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await publishing
        await within(bus.publish("chatroom", "3"))
        assert server.received == [["1", "2", "3"]]


# --- Kafka -------------------------------------------------------------------------


async def _create_topic(name: str, partitions: int, configs: dict[str, str]) -> None:
    admin = AIOKafkaAdminClient(bootstrap_servers=KAFKA_URL.removeprefix("kafka://"))
    await admin.start()
    try:
        await admin.create_topics([NewTopic(name, partitions, 1, topic_configs=configs)])
    finally:
        await admin.close()


@pytest.mark.integration
@pytest.mark.kafka
async def test_kafka_keeps_the_order_in_a_topic_with_several_partitions(channel: str) -> None:
    await _create_topic(channel, 6, {})
    messages = [f"{number:0100}" for number in range(1000)]
    async with Broadcast(KAFKA_URL) as bus, bus.subscribe(channel) as subscriber:
        assert await within(bus.publish_some(channel, messages), 20) == 1000
        assert await receive(subscriber, 1000, 20) == messages


@pytest.mark.integration
@pytest.mark.kafka
async def test_kafka_partitions_without_a_leader_are_left_out(
    channel: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _create_topic(channel, 6, {})
    async with Broadcast(KAFKA_URL) as bus, bus.subscribe(channel) as subscriber:
        assert isinstance(bus._backend, KafkaBackend)
        cluster = bus._backend._producer.client.cluster
        monkeypatch.setattr(cluster, "available_partitions_for_topic", lambda _topic: {4})
        for number in range(20):
            await within(bus.publish_some(channel, [f"{number}a", f"{number}b"]), 20)
        messages = [f"{number}{half}" for number in range(20) for half in "ab"]
        assert await receive(subscriber, 40, 20) == messages
        assert {p.partition for p, n in bus._backend._next_offsets.items() if n} == {4}


@pytest.mark.integration
@pytest.mark.kafka
async def test_kafka_refuses_a_channel_that_is_not_a_topic_name() -> None:
    async with Broadcast(KAFKA_URL) as bus:
        with pytest.raises(ValueError, match="not a valid Kafka topic name"):
            await within(bus.publish_some("two words", ["1", "2"]))


@pytest.mark.integration
@pytest.mark.kafka
async def test_nothing_follows_a_batch_that_kafka_refuses(channel: str) -> None:
    await _create_topic(channel, 1, {"max.message.bytes": "20000"})
    before = [f"{number:0100}" for number in range(400)]
    too_long = "x" * 50_000
    async with Broadcast(KAFKA_URL) as bus, bus.subscribe(channel) as subscriber:
        assert await within(bus.publish_some(channel, [*before, too_long, "after"]), 20) == 400
        with pytest.raises(MessageSizeTooLargeError):
            await within(bus.publish_some(channel, [too_long, "after"]), 20)
        assert await within(bus.publish_some(channel, ["after", "last"]), 20) == 2
        assert await receive(subscriber, 402, 20) == [*before, "after", "last"]


# --- Pulsar ------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.pulsar
async def test_disconnect_ends_a_call_for_pulsar_in_progress(channel: str) -> None:
    bus = Broadcast(PULSAR_URL)
    await bus.connect()
    await bus.publish(channel, "first")
    publishing = asyncio.create_task(
        publish_all(bus, channel, [str(number) for number in range(200_000)])
    )
    await asyncio.sleep(0.2)
    await within(bus.disconnect())
    with pytest.raises(BroadcastDisconnected):
        await within(publishing)
