"""Exercise the public interface from the installed wheel without any broker extras."""
# ruff: noqa: INP001 - Standalone CI command.

import asyncio
from typing import assert_type

from broadcaster import Broadcast, Event


async def consume() -> None:
    """Round-trip an in-memory message using only the public package exports."""
    async with Broadcast("memory://") as broker, broker.subscribe("news") as subscriber:
        await broker.publish("news", "hello")
        event = assert_type(await subscriber.get(), Event)
        if event != Event("news", "hello"):
            raise RuntimeError(f"Unexpected message {event!r}")


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(consume(), timeout=5))
