"""The Kafka backend, against a real broker."""

import asyncio
import logging
import os
import socket
import ssl
from typing import Any
from uuid import uuid4

import pytest
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition
from aiokafka.client import AIOKafkaClient
from aiokafka.errors import KafkaError, KafkaTimeoutError

from broadcaster import Broadcast, BroadcastDisconnected
from broadcaster._backends.kafka import KafkaBackend
from broadcaster._base import Subscriber
from tests.helpers import receive, within

pytestmark = [pytest.mark.integration, pytest.mark.kafka]

KAFKA_URL = os.getenv("BROADCASTER_KAFKA_URL", "kafka://localhost:9092")


@pytest.fixture
def topics() -> tuple[str, str]:
    """Two topics that no earlier test wrote to."""
    run = uuid4().hex
    return f"one-{run}", f"two-{run}"


async def assert_nothing_arrives(subscriber: Subscriber) -> None:
    with pytest.raises(TimeoutError):
        await within(subscriber.get(), 1)


async def test_messages_published_right_after_subscribing_arrive(topics: tuple[str, str]) -> None:
    one, _ = topics
    async with Broadcast(KAFKA_URL) as broadcast:
        # The first subscribe creates the topic, the second one finds it.
        for message in ("first", "second"):
            async with broadcast.subscribe(one) as subscriber:
                await broadcast.publish(one, message)
                assert await receive(subscriber, 1) == [message]


async def test_leaving_one_channel_keeps_the_other(topics: tuple[str, str]) -> None:
    one, two = topics
    async with Broadcast(KAFKA_URL) as broadcast, broadcast.subscribe(one) as staying:
        async with broadcast.subscribe(two) as leaving:
            await broadcast.publish(one, "1")
            await broadcast.publish(two, "2")
            assert await receive(staying, 1) == ["1"]
            assert await receive(leaving, 1) == ["2"]
        await broadcast.publish(one, "still here")
        assert await receive(staying, 1) == ["still here"]


async def test_an_idle_consumer_does_not_hold_up_a_change_of_channels(
    topics: tuple[str, str],
) -> None:
    one, two = topics
    async with Broadcast(KAFKA_URL) as broadcast, broadcast.subscribe(one):
        async with broadcast.subscribe(two):
            pass
        async with asyncio.timeout(5):
            for _ in range(10):
                async with broadcast.subscribe(two):
                    pass


async def test_other_channels_coming_and_going_lose_and_repeat_nothing(
    topics: tuple[str, str],
) -> None:
    one, two = topics
    count = 300

    async def publish(publisher: Broadcast) -> None:
        for number in range(count):
            await publisher.publish(one, str(number))

    async with (
        Broadcast(KAFKA_URL) as broadcast,
        Broadcast(KAFKA_URL) as publisher,
        broadcast.subscribe(one) as subscriber,
    ):
        publishing = asyncio.create_task(publish(publisher))
        while not publishing.done():
            await asyncio.sleep(0.01)
            async with broadcast.subscribe(two):
                pass
        await publishing
        assert await receive(subscriber, count) == [str(number) for number in range(count)]
        await assert_nothing_arrives(subscriber)


async def test_leaving_a_channel_during_an_outage_keeps_the_others(
    topics: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_broker_answers(*_: object) -> bool:
        return False

    one, two = topics
    async with (
        Broadcast(KAFKA_URL) as broadcast,
        Broadcast(KAFKA_URL) as publisher,
        broadcast.subscribe(one) as staying,
    ):
        await publisher.publish(one, "before")
        assert await receive(staying, 1) == ["before"]
        with monkeypatch.context() as outage:
            async with broadcast.subscribe(two):
                outage.setattr(AIOKafkaClient, "_metadata_update", no_broker_answers)
            await publisher.publish(one, "during")
        await publisher.publish(one, "after")
        assert await receive(staying, 2) == ["during", "after"]
        await assert_nothing_arrives(staying)


async def test_a_cancelled_subscribe_leaves_the_other_channel_as_it_was(
    topics: tuple[str, str],
) -> None:
    one, two = topics

    async def subscribe() -> None:
        async with broadcast.subscribe(two):
            pass

    async with Broadcast(KAFKA_URL) as broadcast, broadcast.subscribe(one) as staying:
        # Each delay ends the subscribe at another step.
        for number, delay in enumerate((0, 0.003, 0.01, 0.03, 0.1)):
            subscribing = asyncio.create_task(subscribe())
            await asyncio.sleep(delay)
            subscribing.cancel()
            await within(asyncio.gather(subscribing, return_exceptions=True))
            assert isinstance(broadcast._backend, KafkaBackend)
            assert broadcast._backend._consumer.subscription() == {one}
            await broadcast.publish(one, str(number))
            assert await receive(staying, 1) == [str(number)]


async def test_disconnect_ends_a_subscribe_that_waits_for_its_topic(
    topics: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def assign_nothing(_backend: KafkaBackend) -> set[TopicPartition]:
        await asyncio.sleep(0.01)
        return set()

    async def subscribe() -> None:
        async with broadcast.subscribe(topics[0]):
            pass

    monkeypatch.setattr(KafkaBackend, "_update_subscription", assign_nothing)
    broadcast = Broadcast(KAFKA_URL)
    await broadcast.connect()
    subscribing = asyncio.create_task(subscribe())
    await asyncio.sleep(0.5)
    await within(broadcast.disconnect())
    with pytest.raises(BroadcastDisconnected):
        await within(subscribing)


async def test_a_topic_that_is_not_assigned_in_time_is_named(
    topics: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = topics
    async with Broadcast(KAFKA_URL) as broadcast, broadcast.subscribe(one) as staying:
        with monkeypatch.context() as slow:
            slow.setattr("broadcaster._backends.kafka.SUBSCRIBE_TIMEOUT_SECONDS", 0)
            with pytest.raises(KafkaTimeoutError, match=two):
                async with broadcast.subscribe(two):
                    pass
        await broadcast.publish(one, "still here")
        assert await receive(staying, 1) == ["still here"]


async def test_no_message_arrives_from_a_channel_that_was_left(topics: tuple[str, str]) -> None:
    one, two = topics
    async with Broadcast(KAFKA_URL) as broadcast:
        async with broadcast.subscribe(one):
            pass
        await broadcast.publish(one, "nobody listens")
        async with broadcast.subscribe(two) as subscriber:
            await assert_nothing_arrives(subscriber)
        async with broadcast.subscribe(one) as subscriber:
            await assert_nothing_arrives(subscriber)
            await broadcast.publish(one, "listening again")
            assert await receive(subscriber, 1) == ["listening again"]


async def test_a_channel_that_cannot_be_a_topic_is_refused_at_once() -> None:
    async with Broadcast(KAFKA_URL) as broadcast:
        for channel in ("room:1", "two words", "é", "", "..", "x" * 250):
            with pytest.raises(ValueError, match="not a valid Kafka topic name"):
                await within(broadcast.publish(channel, "hello"))
            with pytest.raises(ValueError, match="not a valid Kafka topic name"):
                async with broadcast.subscribe(channel):
                    pass


async def test_messages_that_are_not_text_are_skipped(
    topics: tuple[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    one, _ = topics
    producer = AIOKafkaProducer(bootstrap_servers=KAFKA_URL.removeprefix("kafka://"))
    await producer.start()
    try:
        async with Broadcast(KAFKA_URL) as broadcast, broadcast.subscribe(one) as subscriber:
            await producer.send_and_wait(one, key=b"deleted", value=None)
            await producer.send_and_wait(one, b"\xff-not-utf8")
            await broadcast.publish(one, "text")
            assert await receive(subscriber, 1) == ["text"]
    finally:
        await producer.stop()
    warnings = [r for r in caplog.records if r.name == "broadcaster._backends.kafka"]
    assert len(warnings) == 1
    assert "not-utf8" not in caplog.text


async def test_a_failed_connect_leaves_nothing_open_and_logs_nothing_itself(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    unclosed: list[str] = []
    asyncio.get_running_loop().set_exception_handler(
        lambda _loop, context: unclosed.append(context["message"])
    )
    with socket.socket() as closed_port:
        closed_port.bind(("127.0.0.1", 0))
        port = closed_port.getsockname()[1]
    broadcast = Broadcast(f"kafka://127.0.0.1:{port}")
    with pytest.raises(KafkaError):
        await within(broadcast.connect(), 30)
    await broadcast.disconnect()
    del broadcast
    assert unclosed == []
    ours = [r for r in caplog.records if r.name == "root" or r.name.startswith("broadcaster")]
    assert [r.getMessage() for r in ours if r.levelno >= logging.WARNING] == []
    assert [r for r in ours if r.name == "root"] == []


async def test_producer_is_stopped_when_the_consumer_does_not_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(_consumer: AIOKafkaConsumer) -> None:
        raise OSError("the consumer cannot connect")

    stopped: list[AIOKafkaProducer] = []
    stop = AIOKafkaProducer.stop

    async def record_stop(producer: AIOKafkaProducer) -> None:
        await stop(producer)
        stopped.append(producer)

    monkeypatch.setattr(AIOKafkaConsumer, "start", refuse)
    monkeypatch.setattr(AIOKafkaProducer, "stop", record_stop)
    with pytest.raises(OSError, match="the consumer cannot connect"):
        await within(Broadcast(KAFKA_URL).connect())
    assert len(stopped) == 1


async def test_a_failed_cleanup_does_not_hide_why_connect_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(_consumer: AIOKafkaConsumer) -> None:
        raise OSError("the consumer cannot connect")

    stop = AIOKafkaProducer.stop

    async def stop_and_fail(producer: AIOKafkaProducer) -> None:
        await stop(producer)
        raise RuntimeError("the producer cannot stop")

    monkeypatch.setattr(AIOKafkaConsumer, "start", refuse)
    monkeypatch.setattr(AIOKafkaProducer, "stop", stop_and_fail)
    with pytest.raises(OSError, match="the consumer cannot connect"):
        await within(Broadcast(KAFKA_URL).connect())


async def test_both_clients_use_the_settings_of_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clients: list[dict[str, Any]] = []

    class RecordedClient:
        def __init__(self, **options: Any) -> None:
            clients.append(options)

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

    monkeypatch.setattr("broadcaster._backends.kafka.AIOKafkaProducer", RecordedClient)
    monkeypatch.setattr("broadcaster._backends.kafka.AIOKafkaConsumer", RecordedClient)
    settings = {
        "KAFKA_SECURITY_PROTOCOL": "SASL_SSL",
        "KAFKA_SASL_MECHANISM": "SCRAM-SHA-512",
        "KAFKA_PLAIN_USERNAME": "alice",
        "KAFKA_PLAIN_PASSWORD": "example",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    broadcast = Broadcast("kafka://one:9092,two:9093")
    await broadcast._backend.connect()
    assert len(clients) == 2
    for options in clients:
        assert options["bootstrap_servers"] == ["one:9092", "two:9093"]
        assert options["security_protocol"] == "SASL_SSL"
        assert options["sasl_mechanism"] == "SCRAM-SHA-512"
        assert options["sasl_plain_username"] == "alice"
        assert options["sasl_plain_password"] == settings["KAFKA_PLAIN_PASSWORD"]
        assert options["ssl_context"].verify_mode is ssl.CERT_REQUIRED
        assert options["ssl_context"].check_hostname


@pytest.mark.parametrize("variable", ["KAFKA_SSL_CAFILE", "KAFKA_SSL_CERTFILE"])
def test_tls_files_that_cannot_be_read_are_refused_with_a_clear_error(
    monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    monkeypatch.setenv("KAFKA_SECURITY_PROTOCOL", "SSL")
    monkeypatch.setenv(variable, "/no/such/file")
    with pytest.raises(ValueError, match=variable) as raised:
        Broadcast(KAFKA_URL)
    assert isinstance(raised.value.__cause__, OSError)
