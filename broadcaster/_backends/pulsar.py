import asyncio
import contextlib
import logging
import threading
from collections.abc import Callable, Coroutine, Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any, cast
from urllib.parse import ParseResult, urlparse

import pulsar

from broadcaster._backends.base import BroadcastBackend, override
from broadcaster._base import Event

logger = logging.getLogger(__name__)

# How long disconnect() waits for the broker to answer the calls in progress.
CLOSE_GRACE_SECONDS = 2.0
# How often a send that waits for its answer looks whether the client is closed.
CLOSED_POLL_SECONDS = 0.1
# How long subscribe() waits for the last message of a topic that has messages.
LAST_MESSAGE_TIMEOUT_SECONDS = 5.0


def _port_of(url: ParseResult) -> int | None:
    with contextlib.suppress(ValueError):
        return url.port
    # Raised here, not in an except block, so that the parser's error is not its context.
    raise ValueError("The port in the Pulsar URL is not valid")


async def _close(close: Callable[[], None]) -> None:
    """Continue closing other resources even if the broker is unavailable."""
    try:
        await asyncio.to_thread(close)
    except Exception as exc:  # noqa: BLE001 - driver-specific exceptions during cleanup.
        logger.warning("Pulsar cleanup failed (%s)", type(exc).__name__)


def _failed(opening: asyncio.Task[pulsar.Producer] | asyncio.Task[pulsar.Reader]) -> bool:
    return opening.done() and (opening.cancelled() or opening.exception() is not None)


async def _wait_for(task: asyncio.Task[Any]) -> None:
    # asyncio cannot wait for a task that an earlier event loop has done.
    if not task.done():
        await asyncio.wait({task})


async def _close_when_open(
    opening: asyncio.Task[pulsar.Producer] | asyncio.Task[pulsar.Reader],
) -> None:
    await _wait_for(opening)
    if not _failed(opening):
        await _close(opening.result().close)


def _open_reader(client: pulsar.Client, channel: str) -> pulsar.Reader:
    """Open a reader that starts after the last message that the topic has now.

    A reader that starts at "latest" and has not received anything does so again whenever its
    client reconnects, and skips what was published meanwhile. One that starts at a message ID
    goes on from there.
    """
    start: Any = pulsar.MessageId.latest
    topic = client.get_topic_partitions(channel)[0]
    # Pulsar has no such ID for a topic with partitions, or one that it does not store.
    if topic.startswith("persistent://") and topic.endswith(channel):
        # Reads the last message again. A consumer could ask for its ID, but would leave a
        # subscription on the broker if this process ended meanwhile.
        last = client.create_reader(channel, start, start_message_id_inclusive=True)
        try:
            if last.has_message_available():
                timeout = int(LAST_MESSAGE_TIMEOUT_SECONDS * 1000)
                start = last.read_next(timeout_millis=timeout).message_id()
            else:
                start = pulsar.MessageId.earliest
        except pulsar.Timeout:
            logger.debug("The last message of a Pulsar topic did not arrive")
        finally:
            last.close()
    return cast("pulsar.Reader", client.create_reader(channel, start))


def _send_some(
    producer: pulsar.Producer, contents: Sequence[bytes], closed: threading.Event
) -> int:
    """Send in order without waiting for each answer.

    Returns how many the broker took before the first that failed, or raises when it is none.
    """
    answers = threading.Semaphore(0)
    results: list[pulsar.Result | None] = [None] * len(contents)

    def on_answer(position: int, result: pulsar.Result, _message_id: object) -> None:
        results[position] = result
        answers.release()

    unanswered = 0
    for position, content in enumerate(contents):
        producer.send_async(content, partial(on_answer, position))
        unanswered += 1
        # The client refuses a message that is too big before the call returns.
        if results[position] not in (None, pulsar.Result.Ok):
            break
    while unanswered:
        if answers.acquire(timeout=CLOSED_POLL_SECONDS):
            unanswered -= 1
        elif closed.is_set():
            # A client that is closed meanwhile may never answer. Its send() would wait forever.
            break
    for sent, result in enumerate(results):
        if result != pulsar.Result.Ok:
            if sent:
                return sent
            name = result.name if result else "AlreadyClosed"
            error = getattr(pulsar.exceptions, name, pulsar.PulsarException)
            raise error(f"Pulsar error: {name}")
    return len(contents)


class PulsarBackend(BroadcastBackend):
    """Receive messages from all subscribed Pulsar topics via a shared queue."""

    def __init__(self, url: str, max_queue_size: int = 1000) -> None:
        parsed_url = urlparse(url)
        if "@" in url or parsed_url.query or parsed_url.fragment:
            raise ValueError("The Pulsar URL is not valid: it can only have a host and a port")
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
            self._client_closed = threading.Event()

    @override
    async def disconnect(self) -> None:
        if self._client is None:
            return
        client, self._client = self._client, None
        client_closed = self._client_closed
        producers, self._producers = self._producers, {}
        receivers, self._receiver_tasks = self._receiver_tasks, {}
        for receiver in receivers.values():
            receiver.cancel()  # Closes its reader.
        for creating in producers.values():
            self._start_closing(_close_when_open(creating))
        # The driver may never return from a call whose client closes meanwhile.
        closing = {task for task in (*receivers.values(), *self._closing) if not task.done()}
        if closing:
            await asyncio.wait(closing, timeout=CLOSE_GRACE_SECONDS)
        # A shutdown does not wait for the broker, and ends what still does.
        answered = all(task.done() for task in closing)
        await _close(client.close if answered else client.shutdown)
        client_closed.set()
        for creating in producers.values():
            creating.cancel()
            _failed(creating)  # Retrieves its error, which asyncio would log otherwise.

    @override
    async def subscribe(self, channel: str) -> None:
        if self._client is None:
            raise RuntimeError("Not connected to Pulsar broker")
        if channel in self._receiver_tasks:
            return

        opening = asyncio.create_task(asyncio.to_thread(_open_reader, self._client, channel))
        try:
            await asyncio.wait({opening})
        except asyncio.CancelledError:
            # The thread goes on. Left open, its reader would go on receiving.
            self._start_closing(_close_when_open(opening))
            raise
        self._receiver_tasks[channel] = asyncio.create_task(
            self._receiver(channel, opening.result())
        )

    def _start_closing(self, close: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        closing = asyncio.create_task(close)
        self._closing.add(closing)
        closing.add_done_callback(self._closing.discard)
        return closing

    @override
    async def unsubscribe(self, channel: str) -> None:
        task = self._receiver_tasks.pop(channel, None)
        if task is not None:
            task.cancel()
            await _wait_for(task)

    @override
    async def publish(self, channel: str, message: str) -> None:
        await self._send(channel, [str(message).encode()])

    @override
    async def publish_some(self, channel: str, messages: Sequence[str]) -> int:
        return await self._send(channel, [message.encode() for message in messages])

    async def _send(self, channel: str, contents: Sequence[bytes]) -> int:
        if self._client is None:
            raise RuntimeError("Not connected to Pulsar broker")
        client_closed = self._client_closed

        creating = self._producers.get(channel)
        if creating is None or _failed(creating):
            # A task, which publishes at the same time share and a cancelled one leaves behind.
            creating = self._producers[channel] = asyncio.create_task(
                # It would refuse what does not fit in its queue, not wait.
                asyncio.to_thread(self._client.create_producer, channel, block_if_queue_full=True)
            )
        await asyncio.wait({creating})
        if creating.cancelled():
            raise RuntimeError("Not connected to Pulsar broker")
        try:
            return await asyncio.to_thread(_send_some, creating.result(), contents, client_closed)
        except Exception:
            # Another publish that failed on this producer may have replaced it already.
            if self._producers.get(channel) is creating:
                del self._producers[channel]
                # A broker that did not answer the publish may not answer this for as long.
                self._start_closing(_close_when_open(creating))
            raise

    @override
    async def next_published(self) -> Event:
        if self._client is None:
            raise RuntimeError("Not connected to Pulsar broker")
        item = await self._shared_queue.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def _receiver(self, channel: str, reader: pulsar.Reader) -> None:
        """Pass the messages of a channel on to next_published(), and close the reader.

        The Pulsar client reconnects by itself, so an error here means that the reader
        is of no more use. It is passed on too, and ends every subscriber.
        """
        # read_next() holds its thread until a message comes. A few channels would take every
        # thread that the event loop has for all else, publishing and DNS lookups included.
        thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="broadcaster-pulsar")
        loop = asyncio.get_running_loop()
        try:
            while True:
                message = await loop.run_in_executor(thread, reader.read_next)
                try:
                    content = message.data().decode()
                except UnicodeDecodeError:
                    logger.warning("Skipped a Pulsar message that is not UTF-8 text")
                    continue
                await self._shared_queue.put(Event(channel=channel, message=content))
        except Exception as exc:  # noqa: BLE001 - the driver's errors have no common base.
            await self._shared_queue.put(exc)
        finally:
            thread.shutdown(wait=False)
            # Ends the read_next() that a cancelled receiver leaves behind. Python would wait
            # for its thread before it exits. The receiver can be cancelled here too, and
            # disconnect() then waits for the closing.
            await asyncio.shield(self._start_closing(_close(reader.close)))
