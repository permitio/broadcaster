"""Connection pool of the Postgres backend, against a real Postgres."""

import asyncio
import functools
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
LIMIT_VARIABLE = "BROADCASTER_PG_MAX_POOL_SIZE"


class Database:
    """A broadcast URL of its own, and a view of the connections opened with it."""

    def __init__(self, admin: asyncpg.Connection) -> None:
        self._admin = admin
        self._application = f"broadcaster-test-{uuid4().hex}"
        self.url = f"{PG_URL}?application_name={self._application}"

    async def connection_count(self) -> int:
        count = await self._admin.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE application_name = $1",
            self._application,
        )
        assert isinstance(count, int)
        return count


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


# --- size of the pool ----------------------------------------------------------


async def test_starts_with_a_listening_and_a_ready_connection(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(LIMIT_VARIABLE, raising=False)
    async with Broadcast(database.url):
        assert await database.connection_count() == 2


@pytest.mark.parametrize(("limit", "at_start"), [(1, 1), (2, 2), (5, 2)])
async def test_a_limit_below_ten_is_accepted(
    database: Database, monkeypatch: pytest.MonkeyPatch, limit: int, at_start: int
) -> None:
    monkeypatch.setenv(LIMIT_VARIABLE, str(limit))
    async with Broadcast(database.url) as broadcast:
        assert await database.connection_count() == at_start
        async with broadcast.subscribe("chatroom") as subscriber:
            await broadcast.publish("chatroom", "hello")
            assert await receive(subscriber, 1) == ["hello"]


async def test_a_burst_stays_within_the_limit_and_then_shrinks(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(LIMIT_VARIABLE, "4")
    monkeypatch.setattr(
        asyncpg,
        "create_pool",
        functools.partial(asyncpg.create_pool, max_inactive_connection_lifetime=0.5),
    )

    async def publish_from_its_own_broadcast(message: str) -> None:
        async with Broadcast(database.url) as publisher:
            await publisher.publish("chatroom", message)

    messages = [str(number) for number in range(40)]
    async with (
        Broadcast(database.url) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        await asyncio.gather(*map(publish_from_its_own_broadcast, messages))
        assert await database.connection_count() == 4
        assert sorted(await receive(subscriber, 40)) == sorted(messages)
        for _ in range(100):
            if await database.connection_count() <= 2:
                break
            await asyncio.sleep(0.05)
        assert await database.connection_count() <= 2


@pytest.mark.parametrize("value", ["0", "-1", "ten", "2.5", ""])
def test_a_bad_limit_is_refused_with_a_clear_error(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(LIMIT_VARIABLE, value)
    with pytest.raises(ValueError, match=f"{LIMIT_VARIABLE} must be .*{value!r}"):
        Broadcast(PG_URL)


# --- one connection shared by publish, subscribe and unsubscribe -----------------


async def test_concurrent_publishes_on_one_broadcast(database: Database) -> None:
    messages = [str(number) for number in range(20)]
    async with (
        Broadcast(database.url) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        await asyncio.gather(*(broadcast.publish("chatroom", message) for message in messages))
        assert await receive(subscriber, 20) == messages


async def test_leaving_a_channel_while_publishing_stops_listening_to_it(database: Database) -> None:
    async with Broadcast(database.url) as broadcast, broadcast.subscribe("stays") as subscriber:
        async with broadcast.subscribe("leaves"):
            publishing = asyncio.gather(
                *(broadcast.publish("stays", str(number)) for number in range(20))
            )
            await asyncio.sleep(0)
        await publishing
        assert len(await receive(subscriber, 20)) == 20
        backend = broadcast._backend
        assert isinstance(backend, PostgresBackend)
        assert backend._conn is not None
        listening = await backend._conn.fetch("SELECT pg_listening_channels()")
        assert [row[0] for row in listening] == ["stays"]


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
