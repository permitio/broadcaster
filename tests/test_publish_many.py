"""publish_many(): what arrives, in which order, and what a failure leaves behind."""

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
from broadcaster._backends.base import BroadcastBackend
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


# --- the same on every backend ---------------------------------------------------


@every_url
async def test_every_message_arrives_once_and_in_order(url: str, channel: str) -> None:
    messages = [f"{number} é\n'\"\\" for number in range(2500)]
    async with Broadcast(url) as bus, bus.subscribe(channel) as subscriber:
        await bus.publish(channel, "before")
        await within(bus.publish_many(channel, messages), 20)
        await bus.publish(channel, "after")
        assert await receive(subscriber, 2502, 20) == ["before", *messages, "after"]


@every_url
async def test_equal_messages_all_arrive(url: str, channel: str) -> None:
    messages = ["a", "a", "b", "a", "b", "b", "", ""]
    async with Broadcast(url) as bus, bus.subscribe(channel) as subscriber:
        await bus.publish_many(channel, messages)
        await bus.publish(channel, "after")
        assert await receive(subscriber, 9, 20) == [*messages, "after"]


@every_url
async def test_calls_at_the_same_time_keep_their_own_order(url: str, channel: str) -> None:
    async with Broadcast(url) as bus, bus.subscribe(channel) as subscriber:
        # So that Kafka knows the topic, and the calls really are at the same time.
        await bus.publish(channel, "first")
        await receive(subscriber, 1, 20)
        await asyncio.gather(
            *(bus.publish_many(channel, [f"{call} {n}" for n in range(300)]) for call in "abc"),
            *(bus.publish(channel, f"single {n}") for n in range(20)),
        )
        received = await receive(subscriber, 920, 20)
    for call in "abc":
        assert [m for m in received if m.startswith(call)] == [f"{call} {n}" for n in range(300)]
    assert len([m for m in received if m.startswith("single")]) == 20


async def test_nothing_to_send_does_nothing() -> None:
    await Broadcast("memory://").publish_many("chatroom", [])


async def test_one_text_is_not_a_sequence_of_messages() -> None:
    async with Broadcast("memory://") as bus:
        with pytest.raises(TypeError, match=r"use publish\(\) for one"):
            await bus.publish_many("chatroom", "hello")


async def test_publishing_without_a_connection_is_refused() -> None:
    with pytest.raises(BroadcastDisconnected, match="not connected"):
        await Broadcast("memory://").publish_many("chatroom", ["hello"])


async def test_messages_added_to_the_list_meanwhile_are_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages = ["1", "2"]
    async with Broadcast("memory://") as bus:
        sent: list[str] = []

        async def publish(_channel: str, message: str) -> None:
            messages.append("late")
            sent.append(message)

        monkeypatch.setattr(bus._backend, "publish", publish)
        await bus.publish_many("chatroom", messages)
    assert sent == ["1", "2"]


async def test_the_default_of_a_custom_backend_stops_at_the_first_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with Broadcast("memory://") as bus:
        assert type(bus._backend).publish_many is BroadcastBackend.publish_many
        sent: list[str] = []

        async def publish(_channel: str, message: str) -> None:
            if message == "refused":
                raise OSError("no")
            sent.append(message)

        monkeypatch.setattr(bus._backend, "publish", publish)
        with pytest.raises(OSError, match="no"):
            await bus.publish_many("chatroom", ["1", "2", "refused", "3"])
    assert sent == ["1", "2"]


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
async def test_a_message_the_broker_cannot_take_keeps_all_from_being_sent(
    url: str, channel: str, bad: str, error: type[Exception]
) -> None:
    # More than fits in one transaction, pipeline or batch, so that some would have left.
    messages = [f"{number:0100}" for number in range(1500)]
    async with Broadcast(url) as bus, bus.subscribe(channel) as subscriber:
        with pytest.raises(error):
            await bus.publish(channel, bad)
        with pytest.raises(error):
            await bus.publish_many(channel, [*messages, bad, "never"])
        await bus.publish(channel, "after")
        assert await receive(subscriber, 1, 20) == ["after"]


@pytest.mark.integration
@pytest.mark.postgres
async def test_postgres_takes_the_longest_message(channel: str) -> None:
    messages = ["x" * 7999, "é" * 3999]
    async with Broadcast(POSTGRES_URL) as bus, bus.subscribe(channel) as subscriber:
        await bus.publish_many(channel, messages)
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
    ("messages", "round_trips"),
    [
        ([str(n) for n in range(1000)], 1),
        ([str(n) for n in range(1001)], 2),
        (["a", "b", "a", "b"], 2),
        (["a", "a", "a"], 3),
    ],
    ids=["1000", "1001", "repeated", "equal"],
)
async def test_postgres_round_trips(channel: str, messages: list[str], round_trips: int) -> None:
    async with Broadcast(POSTGRES_URL) as bus, _recorded_statements(bus) as statements:
        await bus.publish_many(channel, messages)
        await asyncio.sleep(0)  # asyncpg calls the logger in the next turn
        assert len(statements) == round_trips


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


async def test_redis_gets_again_only_what_it_did_not_answer() -> None:
    async with scripted_redis(OK, OK, None, OK, OK) as server, Broadcast(server.url) as bus:
        await within(bus.publish_many("chatroom", ["1", "2", "3", "4"]))
        assert server.received == [["1", "2", "3"], ["3", "4"]]


async def test_redis_that_breaks_twice_is_not_tried_a_third_time() -> None:
    async with scripted_redis(OK, None, None, OK) as server, Broadcast(server.url) as bus:
        with pytest.raises(RedisConnectionError):
            await within(bus.publish_many("chatroom", ["1", "2", "3"]))
        assert server.received == [["1", "2"], ["2"]]


async def test_a_refusal_by_redis_is_raised_and_leaves_the_replies_in_step() -> None:
    refusal = b"-NOPERM no access\r\n"
    replies = (OK, refusal, OK, OK, refusal)
    async with scripted_redis(*replies) as server, Broadcast(server.url) as bus:
        with pytest.raises(ResponseError):
            await within(bus.publish_many("chatroom", ["1", "2", "3"]))
        await within(bus.publish("chatroom", "4"))
        with pytest.raises(ResponseError):
            await within(bus.publish("chatroom", "5"))
        assert server.received == [["1", "2", "3", "4", "5"]]


async def test_a_refusal_by_redis_is_raised_when_the_connection_breaks_after_it() -> None:
    replies = (b"-NOPERM no access\r\n", None, OK, OK)
    async with scripted_redis(*replies) as server, Broadcast(server.url) as bus:
        with pytest.raises(ResponseError):
            await within(bus.publish_many("chatroom", ["1", "2", "3"]))
        assert server.received == [["1", "2"], ["2", "3"]]


async def test_redis_that_stops_answering_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("broadcaster._backends.redis.PUBLISH_TIMEOUT_SECONDS", 0.2)
    async with scripted_redis(b"", b"", b"", OK) as server, Broadcast(server.url) as bus:
        with pytest.raises(RedisTimeoutError, match="complete a PUBLISH within"):
            await within(bus.publish_many("chatroom", ["1", "2", "3"]))
        # On a new connection, so that a late reply answers nothing else.
        await within(bus.publish("chatroom", "4"))
        assert server.received == [["1", "2", "3"], ["4"]]


async def test_a_cancelled_batch_leaves_redis_usable() -> None:
    async with scripted_redis(OK, b"", OK + OK) as server, Broadcast(server.url) as bus:
        publishing = asyncio.create_task(bus.publish_many("chatroom", ["1", "2"]))
        for _ in range(500):
            if server.received == [["1", "2"]]:
                break
            await asyncio.sleep(0.01)
        publishing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await publishing
        await within(bus.publish("chatroom", "3"))
        assert server.received == [["1", "2", "3"]]


@pytest.mark.integration
@pytest.mark.redis
async def test_redis_takes_more_than_one_pipeline_holds(channel: str) -> None:
    messages = [f"{number}" + "x" * 300_000 for number in range(12)]
    async with Broadcast(REDIS_URL) as bus, bus.subscribe(channel) as subscriber:
        await within(bus.publish_many(channel, messages), 20)
        assert await receive(subscriber, 12, 20) == messages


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
        await within(bus.publish_many(channel, messages), 20)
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
            await within(bus.publish_many(channel, [str(number)]), 20)
        assert await receive(subscriber, 20, 20) == [str(number) for number in range(20)]
        assert {p.partition for p, n in bus._backend._next_offsets.items() if n} == {4}


@pytest.mark.integration
@pytest.mark.kafka
async def test_kafka_refuses_a_channel_that_is_not_a_topic_name() -> None:
    async with Broadcast(KAFKA_URL) as bus:
        with pytest.raises(ValueError, match="not a valid Kafka topic name"):
            await within(bus.publish_many("two words", ["hello"]))


@pytest.mark.integration
@pytest.mark.kafka
async def test_nothing_follows_a_batch_that_kafka_refuses(channel: str) -> None:
    await _create_topic(channel, 1, {"max.message.bytes": "20000"})
    before = [f"{number:0100}" for number in range(400)]
    async with Broadcast(KAFKA_URL) as bus, bus.subscribe(channel) as subscriber:
        with pytest.raises(MessageSizeTooLargeError):
            await within(bus.publish_many(channel, [*before, "x" * 50_000, "never"]), 20)
        await bus.publish(channel, "after")
        assert await receive(subscriber, 401, 20) == [*before, "after"]


# --- Pulsar ------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.pulsar
async def test_nothing_follows_a_message_that_pulsar_refuses(channel: str) -> None:
    import pulsar  # noqa: PLC0415 - it has no wheel for every Python the unit tests run on.

    too_big = "x" * 6_000_000
    before = [str(number) for number in range(1500)]
    async with Broadcast(PULSAR_URL) as bus, bus.subscribe(channel) as subscriber:
        with pytest.raises(pulsar.MessageTooBig):
            await within(bus.publish(channel, too_big))
        with pytest.raises(pulsar.MessageTooBig):
            await within(bus.publish_many(channel, [*before, too_big, "never"]), 20)
        await within(bus.publish(channel, "after"))
        assert await receive(subscriber, 1501, 20) == [*before, "after"]


@pytest.mark.integration
@pytest.mark.pulsar
async def test_disconnect_ends_a_batch_for_pulsar_in_progress(channel: str) -> None:
    bus = Broadcast(PULSAR_URL)
    await bus.connect()
    await bus.publish(channel, "first")
    publishing = asyncio.create_task(
        bus.publish_many(channel, [str(number) for number in range(200_000)])
    )
    await asyncio.sleep(0.2)
    await within(bus.disconnect())
    with pytest.raises(BroadcastDisconnected):
        await within(publishing)
