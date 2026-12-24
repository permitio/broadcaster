import asyncio
from collections.abc import Sequence

from broadcaster._backends.base import BroadcastBackend, override
from broadcaster._base import Event


class MemoryBackend(BroadcastBackend):
    """Deliver events within a single Broadcast instance."""

    def __init__(self, url: str) -> None:  # noqa: ARG002 - uniform backend constructor.
        self._subscribed: set[str] = set()

    @override
    async def connect(self) -> None:
        self._published: asyncio.Queue[Event] = asyncio.Queue()

    @override
    async def disconnect(self) -> None:
        self._subscribed.clear()

    @override
    async def subscribe(self, channel: str) -> None:
        self._subscribed.add(channel)

    @override
    async def unsubscribe(self, channel: str) -> None:
        self._subscribed.remove(channel)

    @override
    async def publish(self, channel: str, message: str) -> None:
        if channel in self._subscribed:
            await self._published.put(Event(channel=channel, message=message))

    @override
    async def publish_some(self, channel: str, messages: Sequence[str]) -> int:
        for message in messages:
            await self.publish(channel, message)
        return len(messages)

    @override
    async def next_published(self) -> Event:
        return await self._published.get()
