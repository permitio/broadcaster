"""Waits that a test cannot hang in."""

import asyncio
from collections.abc import Awaitable
from typing import TypeVar

from broadcaster._base import Subscriber

T = TypeVar("T")


async def within(awaitable: Awaitable[T], seconds: float = 5) -> T:
    async with asyncio.timeout(seconds):
        return await awaitable


async def receive(subscriber: Subscriber, count: int, seconds: float = 5) -> list[str]:
    """The next ``count`` messages, each of which has to arrive in time."""
    return [(await within(subscriber.get(), seconds)).message for _ in range(count)]
