"""Connection pool of the Postgres backend, against a real Postgres."""

import asyncio
import gc
import os
import threading
from collections.abc import AsyncGenerator
from uuid import uuid4

import asyncpg
import pytest

from broadcaster import Broadcast
from broadcaster._backends.postgres import PostgresBackend
from tests.helpers import receive, within

pytestmark = [pytest.mark.integration, pytest.mark.postgres]

PG_URL = os.getenv(
    "BROADCASTER_POSTGRES_URL",
    "postgres://postgres:postgres@localhost:5432/broadcaster",
)


class Database:
    """A broadcast URL of its own, and a view of the connections opened with it."""

    def __init__(self, admin: asyncpg.Connection) -> None:
        self._admin = admin
        self._application = f"broadcaster-test-{uuid4().hex}"
        self.url = f"{PG_URL}?application_name={self._application}"


def port_of(server: asyncio.Server) -> int:
    port = server.sockets[0].getsockname()[1]
    assert isinstance(port, int)
    return port


async def close_pools() -> None:
    """Close the pools of the running event loop, which the backend keeps open."""
    pools = PostgresBackend._pools
    for key in list(pools):  # a copy: another thread may change it
        if key[0] is asyncio.get_running_loop():
            shared = pools.pop(key)
            if shared.pool is not None:
                shared.pool.terminate()
    await asyncio.sleep(0)


@pytest.fixture
async def database() -> AsyncGenerator[Database]:
    admin = await asyncpg.connect(PG_URL)
    yield Database(admin)
    await admin.close()
    await close_pools()


# --- pools and event loops ---------------------------------------------------------


async def _round_trip(url: str) -> list[str]:
    async with Broadcast(url) as broadcast, broadcast.subscribe("chatroom") as subscriber:
        await broadcast.publish("chatroom", "hello")
        return await receive(subscriber, 1)


@pytest.mark.filterwarnings("ignore:unclosed:ResourceWarning")
def test_the_same_url_works_in_one_event_loop_after_another() -> None:
    assert asyncio.run(_round_trip(PG_URL)) == ["hello"]
    assert asyncio.run(_round_trip(PG_URL)) == ["hello"]
    # The pool of the first loop is gone, not kept for the life of the process.
    assert len(PostgresBackend._pools) == 1
    PostgresBackend._pools.clear()
    gc.collect()


def test_the_same_url_works_in_two_event_loops_at_once() -> None:
    results: list[str] = []
    barrier = threading.Barrier(2)

    async def connect_many_times() -> None:
        async def connect() -> None:
            async with Broadcast(PG_URL):
                pass

        barrier.wait(timeout=10)
        await asyncio.gather(*(connect() for _ in range(20)))
        results.append("connected")
        await close_pools()

    threads = [threading.Thread(target=asyncio.run, args=(connect_many_times(),)) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert results == ["connected", "connected"]


async def test_a_server_that_never_answers_does_not_block_other_urls(database: Database) -> None:
    hung_up = asyncio.Event()

    async def never_answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        writer.transport.abort()
        hung_up.set()

    server = await asyncio.start_server(never_answer, "127.0.0.1", 0)
    port = port_of(server)
    stuck = asyncio.create_task(Broadcast(f"postgres://user@127.0.0.1:{port}/db").connect())
    try:
        await asyncio.sleep(0.1)
        assert await within(_round_trip(database.url)) == ["hello"]
    finally:
        stuck.cancel()
        await asyncio.gather(stuck, return_exceptions=True)
        server.close()
        await within(hung_up.wait())
        await asyncio.sleep(0)
