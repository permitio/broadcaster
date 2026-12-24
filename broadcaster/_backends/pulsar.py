import asyncio
import contextlib
import logging
from urllib.parse import ParseResult, urlparse

import pulsar

from broadcaster._backends.base import BroadcastBackend, override
from broadcaster._base import Event

logger = logging.getLogger(__name__)


def _port_of(url: ParseResult) -> int | None:
    with contextlib.suppress(ValueError):
        return url.port
    # Raised here, not in an except block, so that the parser's error is not its context.
    raise ValueError("The port in the Pulsar URL is not valid")


async def _close(resource: pulsar.Producer | pulsar.Consumer | pulsar.Client) -> None:
    """Continue closing other resources even if the broker is unavailable."""
    try:
        await asyncio.to_thread(resource.close)
    except Exception as exc:  # noqa: BLE001 - driver-specific exceptions during cleanup.
        logger.warning("Pulsar cleanup failed (%s)", type(exc).__name__)


class PulsarBackend(BroadcastBackend):
    """Receive messages from all subscribed Pulsar topics via a shared queue."""

    def __init__(self, url: str, max_queue_size: int = 1000) -> None:
        parsed_url = urlparse(url)
        host = parsed_url.hostname or "localhost"
        self._service_url = f"pulsar://{host}:{_port_of(parsed_url) or 6650}"
        self._max_queue_size = max_queue_size
        self._client: pulsar.Client | None = None
        self._producers: dict[str, pulsar.Producer] = {}
        self._consumers: dict[str, pulsar.Consumer] = {}
        self._receiver_tasks: dict[str, asyncio.Task[None]] = {}

    @override
    async def connect(self) -> None:
        if self._client is None:
            # A new queue, so that nothing from before a disconnect is left in it.
            self._shared_queue: asyncio.Queue[Event | Exception] = asyncio.Queue(
                maxsize=self._max_queue_size
            )
            self._client = await asyncio.to_thread(pulsar.Client, self._service_url)

    @override
    async def disconnect(self) -> None:
        if self._client is None:
            return
        for channel in tuple(self._consumers):
            await self.unsubscribe(channel)
        for producer in self._producers.values():
            await _close(producer)
        self._producers.clear()
        await _close(self._client)
        self._client = None

    @override
    async def subscribe(self, channel: str) -> None:
        if self._client is None:
            raise RuntimeError("Not connected to Pulsar broker")
        if channel in self._consumers:
            return

        consumer = await asyncio.to_thread(
            self._client.subscribe,
            channel,
            subscription_name=f"broadcast_subscription_{channel}",
            consumer_type=pulsar.ConsumerType.Shared,
        )
        self._consumers[channel] = consumer
        self._receiver_tasks[channel] = asyncio.create_task(self._receiver(channel, consumer))

    @override
    async def unsubscribe(self, channel: str) -> None:
        if channel not in self._consumers:
            return
        task = self._receiver_tasks.pop(channel)
        task.cancel()
        try:
            await _close(self._consumers.pop(channel))
        finally:
            await asyncio.gather(task, return_exceptions=True)

    @override
    async def publish(self, channel: str, message: str) -> None:
        if self._client is None:
            raise RuntimeError("Not connected to Pulsar broker")

        if channel not in self._producers:
            self._producers[channel] = await asyncio.to_thread(
                self._client.create_producer, channel
            )
        producer = self._producers[channel]
        try:
            await asyncio.to_thread(producer.send, str(message).encode())
        except Exception:
            # Another publish that failed on this producer may have replaced it already.
            if self._producers.get(channel) is producer:
                del self._producers[channel]
                await _close(producer)
            raise

    @override
    async def next_published(self) -> Event:
        if self._client is None:
            raise RuntimeError("Not connected to Pulsar broker")
        item = await self._shared_queue.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def _receiver(self, channel: str, consumer: pulsar.Consumer) -> None:
        """Pass the messages of a channel on to next_published().

        The Pulsar client reconnects by itself, so an error here means that the consumer
        is of no more use. It is passed on too, and ends every subscriber.
        """
        try:
            while True:
                message = await asyncio.to_thread(consumer.receive)
                await asyncio.to_thread(consumer.acknowledge, message)
                try:
                    content = message.data().decode()
                except UnicodeDecodeError:
                    logger.warning("Skipped a Pulsar message that is not UTF-8 text")
                    continue
                await self._shared_queue.put(Event(channel=channel, message=content))
        except Exception as exc:  # noqa: BLE001 - the driver's errors have no common base.
            await self._shared_queue.put(exc)
