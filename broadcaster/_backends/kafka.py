import asyncio
import os
from urllib.parse import urlparse

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.helpers import create_ssl_context

from broadcaster._backends.base import BroadcastBackend, override
from broadcaster._base import Event


class KafkaBackend(BroadcastBackend):
    """Consume UTF-8 messages from subscribed Kafka topics."""

    def __init__(self, url: str) -> None:
        parsed_url = urlparse(url).netloc
        if "@" in parsed_url:
            raise ValueError("Use KAFKA_PLAIN_USERNAME and KAFKA_PLAIN_PASSWORD for credentials")
        self._servers = parsed_url.split(",")
        self._topics: set[str] = set()
        self._subscribed = asyncio.Event()
        self._security_protocol = os.environ.get("KAFKA_SECURITY_PROTOCOL") or "PLAINTEXT"
        self._sasl_mechanism = os.environ.get("KAFKA_SASL_MECHANISM") or "PLAIN"
        self._sasl_plain_username = os.environ.get("KAFKA_PLAIN_USERNAME")
        self._sasl_plain_password = os.environ.get("KAFKA_PLAIN_PASSWORD")
        self._ssl_keyfile = os.environ.get("KAFKA_SSL_KEYFILE")
        self._ssl_keypassword = os.environ.get("KAFKA_SSL_KEY_PASSWORD")
        self._ssl_cafile = os.environ.get("KAFKA_SSL_CAFILE")
        self._ssl_capath = os.environ.get("KAFKA_SSL_CAPATH")
        self._ssl_certfile = os.environ.get("KAFKA_SSL_CERTFILE")
        self._ssl_context = (
            create_ssl_context(
                cafile=self._ssl_cafile,
                capath=self._ssl_capath,
                certfile=self._ssl_certfile,
                keyfile=self._ssl_keyfile,
                password=self._ssl_keypassword,
            )
            if self._security_protocol in ["SSL", "SASL_SSL"]
            else None
        )

    @override
    async def connect(self) -> None:
        self._producer = AIOKafkaProducer(
            bootstrap_servers=self._servers,
            security_protocol=self._security_protocol,
            ssl_context=self._ssl_context,
            sasl_mechanism=self._sasl_mechanism,
            sasl_plain_username=self._sasl_plain_username,
            sasl_plain_password=self._sasl_plain_password,
        )
        self._consumer = AIOKafkaConsumer(
            bootstrap_servers=self._servers,
            security_protocol=self._security_protocol,
            ssl_context=self._ssl_context,
            sasl_mechanism=self._sasl_mechanism,
            sasl_plain_username=self._sasl_plain_username,
            sasl_plain_password=self._sasl_plain_password,
        )
        try:
            await self._producer.start()
            await self._consumer.start()
        except BaseException:
            await self.disconnect()
            raise

    @override
    async def disconnect(self) -> None:
        try:
            await self._producer.stop()
        finally:
            await self._consumer.stop()
            self._subscribed.clear()
            self._topics.clear()

    @override
    async def subscribe(self, channel: str) -> None:
        # Resolve the topic first. Subscribing to a topic during creation can
        # otherwise leave the consumer without an assignment until its next refresh.
        await self._producer.partitions_for(channel)
        self._topics.add(channel)
        try:
            await self._sync_topics()
        except BaseException:
            await self.unsubscribe(channel)
            raise

    @override
    async def unsubscribe(self, channel: str) -> None:
        self._topics.discard(channel)
        await self._sync_topics()

    async def _sync_topics(self) -> None:
        if not self._topics:
            self._subscribed.clear()
            self._consumer.unsubscribe()
            return

        self._consumer.subscribe(topics=self._topics)
        self._subscribed.set()
        # Each topic change resets all assignments. Wait for the new offsets so
        # messages sent immediately on return are visible on every active topic.
        async with asyncio.timeout(30):
            # aiokafka has no assignment callback outside a consumer group.
            while {tp.topic for tp in self._consumer.assignment()} != self._topics:  # noqa: ASYNC110
                await asyncio.sleep(0.05)
            for partition in self._consumer.assignment():
                await self._consumer.position(partition)

    @override
    async def publish(self, channel: str, message: str) -> None:
        await self._producer.send_and_wait(channel, message.encode("utf8"))

    @override
    async def next_published(self) -> Event:
        while True:
            await self._subscribed.wait()
            message = await self._consumer.getone()
            # A null value is a Kafka tombstone, not a text message.
            if message.value is not None:
                return Event(channel=message.topic, message=message.value.decode("utf8"))
