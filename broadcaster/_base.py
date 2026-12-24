from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlparse

from broadcaster._backends.base import override

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from broadcaster._backends.base import BroadcastBackend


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


class Unsubscribed(Exception):  # noqa: N818 - public exception name.
    """The subscription ended and no queued messages remain."""


def _backend_for(url: str) -> BroadcastBackend:
    """Import only the optional driver selected by the URL."""
    scheme = urlparse(url).scheme
    if scheme in ("redis", "rediss"):
        from broadcaster._backends.redis import RedisBackend

        return RedisBackend(url)
    if scheme in ("postgres", "postgresql"):
        from broadcaster._backends.postgres import PostgresBackend

        return PostgresBackend(url)
    if scheme == "kafka":
        from broadcaster._backends.kafka import KafkaBackend

        return KafkaBackend(url)
    if scheme == "memory":
        from broadcaster._backends.memory import MemoryBackend

        return MemoryBackend(url)
    if scheme == "pulsar":
        from broadcaster._backends.pulsar import PulsarBackend

        return PulsarBackend(url)
    raise ValueError(f"Unsupported backend: {scheme}")


class Broadcast:
    """Share one broker subscription per channel among local subscribers."""

    def __init__(self, url: str) -> None:
        self._backend = _backend_for(url)
        self._subscribers: dict[str, set[asyncio.Queue[Event | None]]] = {}

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(self, *args: object, **kwargs: Any) -> None:
        await self.disconnect()

    async def connect(self) -> None:
        """Connect to the broker and start dispatching incoming events."""
        await self._backend.connect()
        self._subscriptions_lock = asyncio.Lock()
        self._listener_task = asyncio.create_task(self._listener())

    async def disconnect(self) -> None:
        """Stop dispatching and close the backend even if the listener failed."""
        try:
            self._listener_task.cancel()
            await self._listener_task
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if caller is not None and caller.cancelling():
                raise
        finally:
            await self._backend.disconnect()

    async def _listener(self) -> None:
        try:
            while (event := await self._backend.next_published()) is not None:
                for queue in self._subscribers.get(event.channel, ()):
                    queue.put_nowait(event)
        finally:
            for subscribers in self._subscribers.values():
                for queue in subscribers:
                    queue.put_nowait(None)

    async def publish(self, channel: str, message: Any) -> None:  # noqa: ANN401 - backend payload.
        """Publish a message to a channel."""
        await self._backend.publish(channel, message)

    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncGenerator[Subscriber]:
        """Yield a subscriber and detach it on normal exit, exceptions and cancellation."""
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        async with self._subscriptions_lock:
            if self._listener_task.done():
                raise Unsubscribed
            if channel in self._subscribers:
                self._subscribers[channel].add(queue)
            else:
                # A broker can send events before subscribe() returns.
                self._subscribers[channel] = {queue}
                try:
                    await self._backend.subscribe(channel)
                except BaseException:
                    del self._subscribers[channel]
                    raise
        try:
            yield Subscriber(queue)
        finally:
            queue.put_nowait(None)
            async with self._subscriptions_lock:
                self._subscribers[channel].remove(queue)
                if not self._subscribers[channel]:
                    del self._subscribers[channel]
                    if not self._listener_task.done():
                        await self._backend.unsubscribe(channel)


class Subscriber:
    """Consume events from one subscription with get() or async iteration."""

    def __init__(self, queue: asyncio.Queue[Event | None]) -> None:
        self._queue = queue

    async def __aiter__(self) -> AsyncIterator[Event]:
        try:
            while True:
                yield await self.get()
        except Unsubscribed:
            return

    async def get(self) -> Event:
        """Return the next message or raise Unsubscribed when this subscription ends."""
        item = await self._queue.get()
        if item is None:
            self._queue.put_nowait(None)
            raise Unsubscribed
        return item
