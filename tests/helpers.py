"""Waits that a test cannot hang in."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable
from contextlib import asynccontextmanager
from typing import TypeVar

from broadcaster._base import Subscriber

T = TypeVar("T")


async def within(awaitable: Awaitable[T], seconds: float = 5) -> T:
    async with asyncio.timeout(seconds):
        return await awaitable


async def receive(subscriber: Subscriber, count: int, seconds: float = 5) -> list[str]:
    """The next ``count`` messages, each of which has to arrive in time."""
    return [(await within(subscriber.get(), seconds)).message for _ in range(count)]


@asynccontextmanager
async def distant(port: int, delay: float = 0.025) -> AsyncGenerator[int]:
    """A port that leads to ``port`` over a link that takes ``delay`` seconds each way."""
    loop = asyncio.get_running_loop()
    writers: list[asyncio.StreamWriter] = []

    async def forward(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(65536):
            loop.call_later(delay, writer.write, data)
        loop.call_later(delay, writer.close)

    async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        far_reader, far_writer = await asyncio.open_connection("127.0.0.1", port)
        writers.extend((writer, far_writer))
        await asyncio.gather(forward(reader, far_writer), forward(far_reader, writer))

    async with await asyncio.start_server(accept, "127.0.0.1", 0) as server:
        near_port = server.sockets[0].getsockname()[1]
        assert isinstance(near_port, int)
        try:
            yield near_port
        finally:
            for writer in writers:
                writer.close()
                await writer.wait_closed()
