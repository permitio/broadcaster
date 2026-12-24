import asyncio
import logging
import os
import random
import re
import ssl
from collections.abc import Sequence
from typing import Any, cast
from urllib.parse import urlparse

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition
from aiokafka.errors import KafkaError, KafkaTimeoutError
from aiokafka.helpers import create_ssl_context
from aiokafka.producer.message_accumulator import BatchBuilder
from aiokafka.record.default_records import DefaultRecordBatchBuilder

from broadcaster._backends.base import BroadcastBackend, override
from broadcaster._base import Event

logger = logging.getLogger(__name__)

SUBSCRIBE_TIMEOUT_SECONDS = 40.0
ASSIGNMENT_POLL_SECONDS = 0.01
ASSIGNMENT_POLLS = 100
QUIET_SECONDS_BEFORE_CHECK = 1.0
# How long a broker holds a request for messages when there are none. Meanwhile it answers
# nothing else on that connection, so a change of the channels waits for it.
FETCH_WAIT_MILLISECONDS = 100
# The largest message the producer takes, in bytes with its overhead. aiokafka's default.
MAX_REQUEST_SIZE = 1024 * 1024

TOPIC_NAME = re.compile(r"(?!\.{1,2}\Z)[a-zA-Z0-9._-]{1,249}")


def _check_topic_name(channel: str) -> None:
    """Refuse at once what aiokafka would ask the brokers about for 40 seconds."""
    if not TOPIC_NAME.fullmatch(channel):
        raise ValueError(
            f"{channel!r} is not a valid Kafka topic name: use 1 to 249 letters, digits, "
            "'.', '_' and '-'"
        )


def _ssl_context() -> ssl.SSLContext:
    try:
        return create_ssl_context(
            cafile=os.environ.get("KAFKA_SSL_CAFILE"),
            capath=os.environ.get("KAFKA_SSL_CAPATH"),
            certfile=os.environ.get("KAFKA_SSL_CERTFILE"),
            keyfile=os.environ.get("KAFKA_SSL_KEYFILE"),
            password=os.environ.get("KAFKA_SSL_KEY_PASSWORD"),
        )
    except OSError as error:
        # The error of a missing file does not say which file.
        raise ValueError(
            "The files that KAFKA_SSL_CAFILE, KAFKA_SSL_CAPATH, KAFKA_SSL_CERTFILE and "
            f"KAFKA_SSL_KEYFILE name cannot be used: {error}"
        ) from error


class KafkaBackend(BroadcastBackend):
    """Consume UTF-8 messages from subscribed Kafka topics."""

    def __init__(self, url: str) -> None:
        # Credentials belong in the environment variables, wherever the '@' is.
        if "@" in url:
            raise ValueError("Use KAFKA_PLAIN_USERNAME and KAFKA_PLAIN_PASSWORD for credentials")
        self._clients: list[AIOKafkaProducer | AIOKafkaConsumer] = []
        self._channels: set[str] = set()
        # The offset after the last message read from each partition.
        self._next_offsets: dict[TopicPartition, int] = {}
        # Where to go back to in the partitions that a new subscription moved to their end.
        self._resume: dict[TopicPartition, int] = {}
        security_protocol = os.environ.get("KAFKA_SECURITY_PROTOCOL") or "PLAINTEXT"
        self._client_options: dict[str, Any] = {
            "bootstrap_servers": urlparse(url).netloc.split(","),
            "security_protocol": security_protocol,
            "ssl_context": _ssl_context() if security_protocol in ("SSL", "SASL_SSL") else None,
            "sasl_mechanism": os.environ.get("KAFKA_SASL_MECHANISM") or "PLAIN",
            "sasl_plain_username": os.environ.get("KAFKA_PLAIN_USERNAME"),
            "sasl_plain_password": os.environ.get("KAFKA_PLAIN_PASSWORD"),
        }

    @override
    async def connect(self) -> None:
        self._channels.clear()
        self._next_offsets.clear()
        self._resume.clear()
        self._updating = asyncio.Lock()
        self._producer = AIOKafkaProducer(**self._client_options, max_request_size=MAX_REQUEST_SIZE)
        self._consumer = AIOKafkaConsumer(
            **self._client_options, fetch_max_wait_ms=FETCH_WAIT_MILLISECONDS
        )
        self._clients = [self._producer, self._consumer]
        await self._producer.start()
        await self._consumer.start()

    @override
    async def disconnect(self) -> None:
        clients, self._clients = self._clients, []
        results = await asyncio.gather(
            *(client.stop() for client in clients), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    @override
    async def subscribe(self, channel: str) -> None:
        """Subscribe to a topic, and return once messages published from now on arrive.

        Raises:
            ValueError: The channel is not a valid topic name.
            KafkaTimeoutError: Kafka did not assign the topic in time.
            KafkaError: The topic does not exist and is not created on demand, or the
                user may not read it.
        """
        if channel in self._channels:
            return
        _check_topic_name(channel)
        # Waits for the topic to exist: asking for it creates it, where brokers allow that.
        await self._producer.partitions_for(channel)
        self._channels.add(channel)
        try:
            async with asyncio.timeout(SUBSCRIBE_TIMEOUT_SECONDS), self._updating:
                await self._start_reading(channel)
        except TimeoutError:
            self._forget(channel)
            raise KafkaTimeoutError(
                f"Kafka did not assign the topic {channel!r} within "
                f"{SUBSCRIBE_TIMEOUT_SECONDS:g} seconds"
            ) from None
        except BaseException:
            self._forget(channel)
            raise

    @override
    async def unsubscribe(self, channel: str) -> None:
        self._forget(channel)
        async with self._updating:
            if self._channels:
                await self._update_subscription()
            else:
                self._consumer.unsubscribe()

    def _forget(self, channel: str) -> None:
        self._channels.discard(channel)
        for offsets in (self._next_offsets, self._resume):
            for partition in [p for p in offsets if p.topic == channel]:
                del offsets[partition]

    async def _start_reading(self, channel: str) -> None:
        partitions: list[TopicPartition] = []
        while not partitions:
            assigned = await self._update_subscription()
            partitions = [p for p in assigned if p.topic == channel]
        for partition in partitions:
            # Without a position, the consumer starts after the messages published until
            # it gets one.
            self._next_offsets[partition] = await self._consumer.position(partition)

    async def _update_subscription(self) -> set[TopicPartition]:
        """Make the consumer read the current channels, and return its partitions.

        A new subscription moves the consumer to the end of every partition, so it goes
        back to where it was in the ones it had. Where that cannot be done here in time,
        next_published() does it.
        """
        self._resume = dict(self._next_offsets)
        self._consumer.subscribe(topics=list(self._channels))
        for _ in range(ASSIGNMENT_POLLS):
            if self._consumer.assignment():
                break
            await asyncio.sleep(ASSIGNMENT_POLL_SECONDS)
        return self._go_back()

    def _go_back(self) -> set[TopicPartition]:
        """Resume the partitions that the consumer has again, and return all it has."""
        assigned: set[TopicPartition] = set(self._consumer.assignment())
        for partition in assigned & set(self._resume):
            self._consumer.seek(partition, self._resume.pop(partition))
        return assigned

    async def _check_assignment(self) -> None:
        """Subscribe again when a channel has no partitions.

        aiokafka asks the brokers for them once. If they do not answer, because of an
        outage while the channels change, it asks again only after minutes.
        """
        if self._updating.locked():
            return
        async with self._updating:
            if self._channels - {partition.topic for partition in self._go_back()}:
                await self._update_subscription()

    @override
    async def publish(self, channel: str, message: str) -> None:
        _check_topic_name(channel)
        await self._producer.send_and_wait(channel, message.encode("utf8"))

    @override
    async def publish_some(self, channel: str, messages: Sequence[str]) -> int:
        _check_topic_name(channel)
        # Kafka keeps the order within a partition. Without a choice here, each message gets a
        # random one, like the messages of publish(), out of those that have a leader.
        partitions = await self._producer.partitions_for(channel)
        available = self._producer.client.cluster.available_partitions_for_topic(channel)
        partition = random.choice(list(available or partitions))  # noqa: S311 - not a secret.
        sent = 0
        # Kafka takes or refuses a batch as a whole. Waiting for each one leaves no gap when
        # one fails, and costs nothing: aiokafka sends a partition one at a time.
        while count := (batch := self._first_batch(messages[sent:])).record_count():
            try:
                await (await self._producer.send_batch(batch, channel, partition=partition))
            except KafkaError:
                if sent:
                    return sent
                raise
            sent += count
        if not sent:
            # Raises what the producer has against the first message.
            await self.publish(channel, messages[0])
            return 1
        return sent

    def _first_batch(self, messages: Sequence[str]) -> BatchBuilder:
        """Fill a batch with the first messages, up to one that is too large or does not fit."""
        batch = cast("BatchBuilder", self._producer.create_batch())
        for message in messages:
            value = message.encode("utf8")
            size = DefaultRecordBatchBuilder.estimate_size_in_bytes(None, value, [])
            if (
                size > MAX_REQUEST_SIZE
                or batch.append(timestamp=None, key=None, value=value) is None
            ):
                break
        # Closed, so that a publish() at the same time adds nothing to it.
        batch.close()
        return batch

    @override
    async def next_published(self) -> Event:
        while True:
            try:
                async with asyncio.timeout(QUIET_SECONDS_BEFORE_CHECK):
                    message = await self._consumer.getone()
            except TimeoutError:
                await self._check_assignment()
                continue
            partition = TopicPartition(message.topic, message.partition)
            if partition in self._resume:
                # Read after a new subscription moved the consumer: this message comes
                # again, after the ones that were skipped.
                self._go_back()
                continue
            if message.topic not in self._channels:
                continue
            self._next_offsets[partition] = message.offset + 1
            # A null value is a Kafka tombstone, not a text message.
            if message.value is None:
                continue
            try:
                return Event(channel=message.topic, message=message.value.decode("utf8"))
            except UnicodeDecodeError:
                logger.warning("Skipped a Kafka message that is not UTF-8 text")
