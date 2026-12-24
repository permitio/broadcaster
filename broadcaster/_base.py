from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from contextlib import asynccontextmanager
from itertools import islice
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlparse

from broadcaster._backends.base import override

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
        Coroutine,
        Generator,
        Sequence,
    )
    from types import TracebackType

    from broadcaster._backends.base import BroadcastBackend

logger = logging.getLogger(__name__)

# What publish_some() hands to a backend, so that one time limit is enough for it.
MAX_BATCH_MESSAGES = 1000
MAX_BATCH_BYTES = 1024 * 1024


def _first_batch(messages: Sequence[str]) -> list[str]:
    """Copy the first messages, up to one that is not text or that does not fit."""
    batch: list[str] = []
    size = 0
    for message in islice(messages, MAX_BATCH_MESSAGES):
        try:
            size += len(message.encode())
        except (AttributeError, UnicodeEncodeError):
            break
        if size > MAX_BATCH_BYTES:
            break
        batch.append(message)
    return batch


class Event:  # noqa: PLW1641 - mutable events intentionally have no hash.
    """A message received from a channel."""

    def __init__(self, channel: str, message: str) -> None:
        self.channel = channel
        self.message = message

    @override
    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, Event)
            and self.channel == other.channel
            and self.message == other.message
        )

    @override
    def __repr__(self) -> str:
        return f"Event(channel={self.channel!r}, message={self.message!r})"


# What ends a subscriber follows its events: None, or the error of the backend.
_Queue = asyncio.Queue[Event | Exception | None]


class Unsubscribed(Exception):  # noqa: N818 - public exception name.
    """The subscription ended and no queued messages remain."""


class BroadcastDisconnected(ConnectionError):  # noqa: N818 - named like Unsubscribed.
    """The broadcast is not receiving events: connect again, and subscribe again.

    When a backend error is the reason, it is the ``__cause__``.
    """


def _scheme_of(url: str) -> str:
    with contextlib.suppress(ValueError):
        return urlparse(url).scheme
    # Raised here, not in an except block, so that the parser's error is not its context.
    raise ValueError("The broadcast URL is not valid")


def _backend_class(scheme: str) -> Callable[[str], BroadcastBackend]:
    """Import only the optional driver selected by the URL."""
    if scheme in ("redis", "rediss"):
        from broadcaster._backends.redis import RedisBackend

        return RedisBackend
    if scheme in ("postgres", "postgresql"):
        from broadcaster._backends.postgres import PostgresBackend

        return PostgresBackend
    if scheme == "kafka":
        from broadcaster._backends.kafka import KafkaBackend

        return KafkaBackend
    if scheme == "memory":
        from broadcaster._backends.memory import MemoryBackend

        return MemoryBackend
    if scheme == "pulsar":
        from broadcaster._backends.pulsar import PulsarBackend

        return PulsarBackend
    raise ValueError(
        f"Unsupported backend: {scheme!r}. The URL has to start with redis, rediss, postgres, "
        "postgresql, kafka, pulsar or memory, followed by ://"
    )


def _backend_for(url: str) -> BroadcastBackend:
    # SQLAlchemy names a driver in the scheme. The backend has only one, asyncpg.
    url = re.sub(r"^(postgres|postgresql)\+\w+(?=://)", r"\1", url)
    scheme = _scheme_of(url)
    try:
        backend_class = _backend_class(scheme)
    except ModuleNotFoundError as error:
        extra = {"rediss": "redis", "postgresql": "postgres"}.get(scheme, scheme)
        raise ModuleNotFoundError(
            f"The driver for {scheme}:// URLs is not installed: {error}. "
            f"Install permit-broadcaster[{extra}]",
            name=error.name,
        ) from error
    return backend_class(url)


class Broadcast:
    """Share one broker subscription per channel among local subscribers.

    Use it as an async context manager, or call ``connect()`` and ``disconnect()``.

    Args:
        url: Where the broker is. The scheme selects the backend: ``memory``, ``redis``,
            ``rediss``, ``postgres``, ``postgresql``, ``kafka`` or ``pulsar``. A driver in
            the scheme, as in ``postgresql+psycopg``, is ignored.

    Raises:
        ValueError: The URL or a setting of its backend is not valid.
        ImportError: The driver of the backend is not installed.
    """

    # On the class, for subclasses that set up their own backend without calling __init__.
    _connection: _Connection | None = None
    # The one that connect() is opening.
    _opening: _Connection | None = None
    _loop: asyncio.AbstractEventLoop | None = None
    _connect_lock: asyncio.Lock
    _release_task: asyncio.Task[None] | None = None

    def __init__(self, url: str) -> None:
        self._backend = _backend_for(url)

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is None:
            await self.disconnect()
        else:
            await _log_failure("disconnect", self.disconnect())

    async def connect(self) -> None:
        """Connect to the broker and start dispatching incoming events.

        Does nothing when the broadcast is connected already. Once the listener has
        ended, it releases the old connection and opens a new one; the subscribers of
        the old connection have ended and are not moved to the new one. The same goes for
        a connection whose event loop has closed.

        Raises:
            BroadcastDisconnected: disconnect() was called meanwhile.
            RuntimeError: The broadcast is connected in another event loop that is open.
        """
        self._enter_loop()
        async with self._connect_lock:
            if self._connection is not None and not self._connection.ended:
                return
            self._opening = _Connection()
            try:
                self._connection = await self._open(self._opening)
            finally:
                self._opening = None

    async def _open(self, connection: _Connection) -> _Connection:
        if self._connection is not None:
            await _log_failure("disconnect", self.disconnect())
        await self._released()
        connection.check_opening()
        try:
            await connection.run(self._backend.connect(), outlives_caller=False)
            connection.check_opening()
        except BaseException:
            await _log_failure("disconnect", self._release(connection))
            raise
        connection.listener_task = asyncio.create_task(self._listener(connection))
        return connection

    async def disconnect(self) -> None:
        """End every subscriber and release the backend.

        Does nothing when the broadcast is not connected. Ends a connect() that is under
        way, and waits for a disconnect() that is. The backend is released even when the
        caller is cancelled meanwhile. An error that ended the listener is not raised
        here: it was logged, and the subscribers got it.

        Raises:
            RuntimeError: The broadcast is connected in another event loop that is open.
        """
        self._enter_loop()
        connection, self._connection = self._connection, None
        if connection is not None:
            connection.end(None)
            if connection.loop.is_closed():
                # Drivers cannot close a connection of a closed loop. Its loop dropped it.
                await _log_failure("disconnect", self._release(connection))
            else:
                await self._release(connection)
            return
        if self._opening is not None:
            self._opening.end(None)
            # connect() holds the lock until it has released what it opened.
            async with self._connect_lock:
                pass
        await self._released()

    async def _released(self) -> None:
        """Wait for a disconnect() whose caller went on, or was cancelled."""
        if self._release_task is not None and not self._release_task.done():
            await asyncio.wait({self._release_task})

    def _enter_loop(self) -> None:
        """Leave behind what belongs to an earlier event loop."""
        loop = asyncio.get_running_loop()
        if self._loop is loop:
            return
        if (connection := self._connection or self._opening) is not None:
            connection.check_loop()
        self._loop = loop
        self._opening = None
        self._connect_lock = asyncio.Lock()
        self._release_task = None

    async def _release(self, connection: _Connection) -> None:
        async def release() -> None:
            try:
                await connection.stop()
            finally:
                # The end of the event loop cancels this task too.
                await self._backend.disconnect()

        task = self._release_task = asyncio.create_task(release())
        try:
            # Unlike awaiting the task, this leaves it running when the caller is cancelled.
            await asyncio.wait({task})
        except asyncio.CancelledError:
            task.add_done_callback(_log_abandoned_failure)
            raise
        task.result()

    async def _listener(self, connection: _Connection) -> None:
        error: Exception | None = None
        try:
            while (event := await self._backend.next_published()) is not None:
                for queue in connection.queues.get(event.channel, ()):
                    queue.put_nowait(event)
        except Exception as exc:  # noqa: BLE001 - whatever ends the listener ends the subscribers.
            error = exc
            # The text of a driver error can hold what a peer sent, so only its type is logged.
            logger.error("The broadcast listener failed: %s", type(exc).__name__)  # noqa: TRY400
        finally:
            connection.end(error)

    def _connected(self) -> _Connection:
        if self._connection is None:
            raise BroadcastDisconnected("The broadcast is not connected: call connect() first")
        self._connection.check_loop()
        if self._connection.loop.is_closed():
            raise BroadcastDisconnected("The event loop of the connection is closed; connect again")
        return self._connection

    async def publish(self, channel: str, message: str) -> None:
        """Publish a message to a channel.

        A message can arrive twice when the connection breaks before the broker has answered:
        the Redis backend then sends it again on a new one.

        Args:
            channel: The name of the channel, which is a topic in Kafka and Pulsar.
            message: The text to send. What a backend does with anything but a ``str``
                differs: Kafka and PostgreSQL refuse it.

        Raises:
            BroadcastDisconnected: The broadcast is not connected, or it had subscribers
                and its listener has ended. A broadcast that only ever published does
                not need its listener, and goes on for as long as the backend can publish.
            Exception: The error of the broker's driver, when the broker did not take the
                message.
        """
        with self._publishing():
            await self._backend.publish(channel, message)

    async def publish_some(self, channel: str, messages: Sequence[str]) -> int:
        """Publish the first of the messages in one go, and return how many were sent.

        Like ``socket.send()``, this may send fewer than all. Call it again with the rest.
        The messages arrive in their order, each as an event of its own.

        When this raises or is cancelled, no message is known to be sent, but some may have
        been, as with publish(). A message that the broker cannot take is left out together
        with all that follow it, and raises once it is the first.

        Where a subclass overrides publish(), this sends one message through it.

        Args:
            channel: The name of the channel, which is a topic in Kafka and Pulsar.
            messages: The texts to send.

        Returns:
            The number of messages sent, counted from the first. It is 0 only when there
            are no messages.

        Raises:
            TypeError: ``messages`` is one text, not a sequence of them.
            BroadcastDisconnected: As publish() does.
            Exception: The error of the broker's driver, as from publish().
        """
        if isinstance(messages, str):
            raise TypeError("publish_some() takes a sequence of messages: use publish() for one")
        if not messages:
            return 0
        batch = _first_batch(messages)
        overridden = getattr(self.publish, "__func__", None) is not Broadcast.publish
        if overridden or len(batch) < 2:  # noqa: PLR2004 - one message is no batch.
            await self.publish(channel, messages[0])
            return 1
        with self._publishing():
            return await self._backend.publish_some(channel, batch)

    @contextlib.contextmanager
    def _publishing(self) -> Generator[None]:
        connection = self._connected()
        if connection.had_subscribers:
            connection.check_listening()
        try:
            yield
        except Exception as error:
            if connection.ended:
                raise BroadcastDisconnected(
                    "The broadcast is no longer connected; connect again"
                ) from error
            raise

    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncGenerator[Subscriber]:
        """Yield a subscriber and detach it on normal exit, exceptions and cancellation.

        Raises:
            BroadcastDisconnected: The broadcast is not connected, or its listener has
                ended.
        """
        connection = self._connected()
        connection.check_listening()
        queue: _Queue = asyncio.Queue()
        # A broker can send events before subscribe() returns.
        connection.queues.setdefault(channel, set()).add(queue)
        try:
            if connection.channels.get(channel) is not True:
                await connection.run(self._update(connection, channel), outlives_caller=False)
            # The listener may have ended while the backend subscribed.
            connection.check_listening()
            connection.had_subscribers = True
            yield Subscriber(queue)
        except BaseException:
            await _log_failure("unsubscribe", self._remove_queue(connection, channel, queue))
            raise
        await self._remove_queue(connection, channel, queue)

    async def _remove_queue(self, connection: _Connection, channel: str, queue: _Queue) -> None:
        # Before anything that waits, so that a cancelled caller leaves no queue behind.
        connection.queues[channel].discard(queue)
        if not connection.queues[channel]:
            del connection.queues[channel]
        if connection.ended:
            # What ended the connection is in the queue already, and stays its end.
            return
        queue.put_nowait(None)
        if channel not in connection.queues:
            await connection.run(self._update(connection, channel), outlives_caller=True)

    async def _update(self, connection: _Connection, channel: str) -> None:
        """Subscribe to a channel that has subscribers, unsubscribe from one that has none."""
        async with connection.update_lock:
            if connection.ended:
                return
            if channel in connection.queues:
                if connection.channels.get(channel) is not True:
                    connection.channels[channel] = False
                    await self._backend.subscribe(channel)
                    connection.channels[channel] = True
            elif channel in connection.channels:
                del connection.channels[channel]
                await self._backend.unsubscribe(channel)


class _Connection:
    """What a Broadcast keeps from one connect() to the disconnect() after it."""

    listener_task: asyncio.Task[None] | None = None

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.queues: dict[str, set[_Queue]] = {}
        # The channels that the backend was asked for, and whether it subscribed to them. One
        # that it did not is unsubscribed too, because the broker may have subscribed to it.
        self.channels: dict[str, bool] = {}
        # The backend subscribes and unsubscribes one channel at a time, so that a
        # subscribe never overtakes the unsubscribe of the same channel.
        self.update_lock = asyncio.Lock()
        self.updates: set[asyncio.Task[None]] = set()
        self.had_subscribers = False
        self._ended = False
        self.error: Exception | None = None

    @property
    def ended(self) -> bool:
        return self._ended or self.loop.is_closed()

    def end(self, error: Exception | None) -> None:
        """End every subscriber, with ``error`` if there is one. Only the first call counts."""
        if self.ended:
            return
        self._ended = True
        self.error = error
        for queues in self.queues.values():
            for queue in queues:
                queue.put_nowait(error)
        for update in self.updates:
            update.cancel()

    async def run(self, update: Coroutine[Any, Any, None], *, outlives_caller: bool) -> None:
        """Run a connect or an update of the channels, until the connection ends."""
        task = asyncio.create_task(update)
        self.updates.add(task)
        task.add_done_callback(self.updates.discard)
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            task.add_done_callback(_log_abandoned_failure)
            if not outlives_caller:
                task.cancel()
            raise
        if not (self.ended and task.cancelled()):
            task.result()

    async def stop(self) -> None:
        """Cancel the listener, and wait until nothing uses the backend."""
        if self.loop.is_closed():
            return
        tasks = set(self.updates)
        if self.listener_task is not None:
            self.listener_task.cancel()
            tasks.add(self.listener_task)
        if tasks:
            await asyncio.wait(tasks)

    def check_opening(self) -> None:
        if self.ended:
            raise BroadcastDisconnected("The broadcast was disconnected while it was connecting")

    def check_loop(self) -> None:
        if not self.loop.is_closed() and self.loop is not asyncio.get_running_loop():
            raise RuntimeError(
                "The broadcast is connected in another event loop: make one for each event loop"
            )

    def check_listening(self) -> None:
        if self.ended:
            raise BroadcastDisconnected(
                "The broadcast was disconnected or lost its backend; connect again"
            ) from self.error


async def _log_failure(action: str, cleanup: Awaitable[None]) -> None:
    """Await a cleanup whose failure must not replace the exception being handled."""
    try:
        await cleanup
    except Exception as exc:  # noqa: BLE001 - backends raise their own driver's errors.
        logger.warning("Broadcast %s failed: %s", action, type(exc).__name__)


def _log_abandoned_failure(task: asyncio.Task[None]) -> None:
    """Log what nobody awaits. asyncio would log the text of the driver and a traceback."""
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.warning("A cancelled call left a failure: %s", type(error).__name__)


class Subscriber:
    """Consume events from one subscription with get() or async iteration."""

    def __init__(self, queue: _Queue) -> None:
        self._queue = queue

    async def __aiter__(self) -> AsyncIterator[Event]:
        try:
            while True:
                yield await self.get()
        except Unsubscribed:
            return

    async def get(self) -> Event:
        """Return the next message.

        Raises:
            Unsubscribed: The subscription is over, or the backend closed its connection.
            BroadcastDisconnected: The backend failed; the cause is its error.
        """
        item = await self._queue.get()
        if item is not None and not isinstance(item, Exception):
            return item
        # Left in the queue, so that every other get() ends too.
        self._queue.put_nowait(item)
        if item is None:
            raise Unsubscribed("The subscription has ended")
        raise BroadcastDisconnected("The broadcast backend failed; connect again") from item
