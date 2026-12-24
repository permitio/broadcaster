import asyncio
import contextlib
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import ParseResult, urlparse

import pulsar

from broadcaster._backends.base import BroadcastBackend, override
from broadcaster._base import Event

logger = logging.getLogger(__name__)

# How long disconnect() waits for the broker to answer the calls in progress.
CLOSE_GRACE_SECONDS = 2.0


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


def _failed(opening: asyncio.Task[pulsar.Producer] | asyncio.Task[pulsar.Consumer]) -> bool:
    return opening.done() and (opening.cancelled() or opening.exception() is not None)


async def _wait_for(task: asyncio.Task[Any]) -> None:
    # asyncio cannot wait for a task that an earlier event loop has done.
    if not task.done():
        await asyncio.wait({task})


async def _close_when_open(
    opening: asyncio.Task[pulsar.Producer] | asyncio.Task[pulsar.Consumer],
) -> None:
    await _wait_for(opening)
    if not _failed(opening):
        await _close(opening.result())


class PulsarBackend(BroadcastBackend):
    """Receive messages from all subscribed Pulsar topics via a shared queue."""

    def __init__(self, url: str, max_queue_size: int = 1000) -> None:
        parsed_url = urlparse(url)
        if "@" in parsed_url.path + parsed_url.query + parsed_url.fragment:
            # What looks like the host is the user name.
            raise ValueError("The Pulsar URL is not valid: it has an '@' after its host")
        host = parsed_url.hostname or "localhost"
        self._service_url = f"pulsar://{host}:{_port_of(parsed_url) or 6650}"
        self._max_queue_size = max_queue_size
        self._client: pulsar.Client | None = None
        self._producers: dict[str, asyncio.Task[pulsar.Producer]] = {}
        self._receiver_tasks: dict[str, asyncio.Task[None]] = {}
        # asyncio itself keeps no task alive.
        self._closing: set[asyncio.Task[None]] = set()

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
        client, self._client = self._client, None
        producers, self._producers = self._producers, {}
        for channel in tuple(self._receiver_tasks):
            await self.unsubscribe(channel)
        # The driver may never return from a call whose client closes meanwhile.
        in_progress = self._closing.union(p for p in producers.values() if not p.done())
        if in_progress:
            await asyncio.wait(in_progress, timeout=CLOSE_GRACE_SECONDS)
        for creating in producers.values():
            if creating.done():
                await _close_when_open(creating)
        # Also ends what still waits for the broker.
        await _close(client)
        for creating in producers.values():
            creating.cancel()
            _failed(creating)  # Retrieves its error, which asyncio would log otherwise.

    @override
    async def subscribe(self, channel: str) -> None:
        if self._client is None:
            raise RuntimeError("Not connected to Pulsar broker")
        if channel in self._receiver_tasks:
            return

        opening = asyncio.create_task(
            asyncio.to_thread(
                self._client.subscribe,
                channel,
                subscription_name=f"broadcast_subscription_{channel}",
                consumer_type=pulsar.ConsumerType.Shared,
            )
        )
        try:
            await asyncio.wait({opening})
        except asyncio.CancelledError:
            # The thread goes on. Left open, its consumer would take messages of the channel.
            self._close_in_background(opening)
            raise
        self._receiver_tasks[channel] = asyncio.create_task(
            self._receiver(channel, opening.result())
        )

    def _close_in_background(
        self, opening: asyncio.Task[pulsar.Producer] | asyncio.Task[pulsar.Consumer]
    ) -> None:
        closing = asyncio.create_task(_close_when_open(opening))
        self._closing.add(closing)
        closing.add_done_callback(self._closing.discard)

    @override
    async def unsubscribe(self, channel: str) -> None:
        task = self._receiver_tasks.pop(channel, None)
        if task is not None:
            task.cancel()
            await _wait_for(task)

    @override
    async def publish(self, channel: str, message: str) -> None:
        if self._client is None:
            raise RuntimeError("Not connected to Pulsar broker")

        creating = self._producers.get(channel)
        if creating is None or _failed(creating):
            # A task, which publishes at the same time share and a cancelled one leaves behind.
            creating = self._producers[channel] = asyncio.create_task(
                asyncio.to_thread(self._client.create_producer, channel)
            )
        await asyncio.wait({creating})
        if creating.cancelled():
            raise RuntimeError("Not connected to Pulsar broker")
        try:
            await asyncio.to_thread(creating.result().send, str(message).encode())
        except Exception:
            # Another publish that failed on this producer may have replaced it already.
            if self._producers.get(channel) is creating:
                del self._producers[channel]
                # A broker that did not answer the publish may not answer this for as long.
                self._close_in_background(creating)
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
        """Pass the messages of a channel on to next_published(), and close the consumer.

        The Pulsar client reconnects by itself, so an error here means that the consumer
        is of no more use. It is passed on too, and ends every subscriber.
        """
        # receive() holds its thread until a message comes. A few channels would take every
        # thread that the event loop has for all else, publishing and DNS lookups included.
        thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="broadcaster-pulsar")
        loop = asyncio.get_running_loop()
        try:
            while True:
                message = await loop.run_in_executor(thread, consumer.receive)
                await asyncio.to_thread(consumer.acknowledge, message)
                try:
                    content = message.data().decode()
                except UnicodeDecodeError:
                    logger.warning("Skipped a Pulsar message that is not UTF-8 text")
                    continue
                await self._shared_queue.put(Event(channel=channel, message=content))
        except Exception as exc:  # noqa: BLE001 - the driver's errors have no common base.
            await self._shared_queue.put(exc)
        finally:
            # Ends the receive() that a cancelled receiver leaves behind. Python would wait
            # for its thread before it exits.
            await _close(consumer)
            thread.shutdown(wait=False)
