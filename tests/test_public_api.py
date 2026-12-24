"""What applications import, override and annotate. The type check covers this file too."""

import asyncio
from collections.abc import AsyncIterable, Callable
from typing import assert_type

import pytest

from broadcaster import Broadcast, Event, Subscriber
from broadcaster._backends.base import BroadcastBackend, override


class QueueBackend(BroadcastBackend):
    """A custom backend, with the parameter names that the base class had in 0.2.7."""

    def __init__(self) -> None:
        self.groups: set[str] = set()
        self.events: asyncio.Queue[Event] = asyncio.Queue()

    @override
    async def connect(self) -> None:
        pass

    @override
    async def disconnect(self) -> None:
        pass

    @override
    async def subscribe(self, group: str) -> None:
        self.groups.add(group)

    @override
    async def unsubscribe(self, group: str) -> None:
        self.groups.remove(group)

    @override
    async def publish(self, channel: str, message: str) -> None:
        self.events.put_nowait(Event(channel, message))

    @override
    async def next_published(self) -> Event:
        return await self.events.get()


class CustomBroadcast(Broadcast):
    """Brings its own backend, without calling ``Broadcast.__init__``."""

    def __init__(self, _url: str) -> None:
        self._backend = QueueBackend()


async def next_message(subscriber: Subscriber) -> str:
    return (await subscriber.get()).message


async def first_message(events: AsyncIterable[Event]) -> str:
    async for event in events:
        assert_type(event, Event)
        return assert_type(event.message, str)
    pytest.fail("The subscription ended without an event")


@pytest.mark.parametrize("make", [Broadcast, CustomBroadcast])
async def test_an_application_uses_a_broadcast_with_its_types(
    make: Callable[[str], Broadcast],
) -> None:
    async with asyncio.timeout(5), make("memory://") as bus, bus.subscribe("a") as subscriber:
        assert_type(bus, Broadcast)
        await bus.publish(channel="a", message="1")
        await bus.publish("a", "2")
        assert await first_message(subscriber) == "1"
        assert await next_message(subscriber) == "2"
        await bus.publish("a", "3")
        assert assert_type(await subscriber.get(), Event) == Event("a", "3")


async def test_entering_a_subclass_keeps_its_type() -> None:
    async with CustomBroadcast("custom://") as bus:
        assert_type(bus, CustomBroadcast)


async def test_only_the_type_check_refuses_a_message_that_is_not_text() -> None:
    async with asyncio.timeout(5), Broadcast("memory://") as bus, bus.subscribe("a") as subscriber:
        await bus.publish("a", 1)  # ty: ignore[invalid-argument-type]  # what this test is about.
        assert (await subscriber.get()).message == 1
