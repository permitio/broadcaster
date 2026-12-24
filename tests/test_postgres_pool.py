"""Connection pool of the Postgres backend, against a real Postgres."""

import asyncio
import functools
import gc
import logging
import os
import socket
import threading
from collections.abc import AsyncGenerator, Callable
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import pytest

from broadcaster import Broadcast
from broadcaster._backends.postgres import PostgresBackend
from broadcaster._base import BroadcastDisconnected, Unsubscribed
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

    async def connection_ids(self) -> set[int]:
        rows = await self._admin.fetch(
            "SELECT pid FROM pg_stat_activity WHERE application_name = $1", self._application
        )
        return {row["pid"] for row in rows}

    async def last_command(self, connection_id: int) -> str:
        command = await self._admin.fetchval(
            "SELECT query FROM pg_stat_activity WHERE pid = $1", connection_id
        )
        assert isinstance(command, str)
        return command

    async def kill_connection(self, connection_id: int) -> None:
        await self._admin.fetch("SELECT pg_terminate_backend($1)", connection_id)

    async def kill_connections(self) -> None:
        await self._admin.fetch(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = $1",
            self._application,
        )

    async def cancel_commands(self) -> None:
        await self._admin.fetch(
            "SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE application_name = $1",
            self._application,
        )

    async def wait_for_connection_count(self, expected: int) -> None:
        for _ in range(100):
            if await self.connection_count() == expected:
                return
            await asyncio.sleep(0.05)
        assert await self.connection_count() == expected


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


async def test_disconnect_during_a_burst_of_publishes(database: Database) -> None:
    broadcast = Broadcast(database.url)
    await broadcast.connect()
    publishing = asyncio.gather(
        *(broadcast.publish("chatroom", str(number)) for number in range(20)),
        return_exceptions=True,
    )
    await asyncio.sleep(0)
    await broadcast.disconnect()
    errors = [error for error in await publishing if error is not None]
    assert errors
    assert all(isinstance(error, BroadcastDisconnected) for error in errors)
    # The interrupted connection is replaced, not handed to the next Broadcast.
    assert await _round_trip(database.url) == ["hello"]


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


# --- lost connections ----------------------------------------------------------------


async def test_a_killed_connection_ends_the_subscriber_and_frees_its_place(
    database: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(LIMIT_VARIABLE, "1")
    async with (
        Broadcast(database.url) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        await database.kill_connections()
        with pytest.raises(Unsubscribed):
            await within(subscriber.get())
    assert await within(_round_trip(database.url)) == ["hello"]
    # Once, for the lost connection, and not for the ones that ended with a disconnect.
    (warning,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "Lost the Postgres connection" in warning.getMessage()


class SilentProxy:
    """Forwards to Postgres until ``silence()``, then swallows everything.

    New connections are refused from then on, or forwarded after a ``failover()``.
    """

    def __init__(self) -> None:
        self._refusing = False
        self._silent: set[asyncio.StreamWriter] = set()
        self._to_postgres: set[asyncio.StreamWriter] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self._server: asyncio.Server
        self._handlers: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        parts = urlsplit(PG_URL)
        host, port = parts.hostname or "localhost", parts.port or 5432

        async def forward(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            self._writers.add(writer)
            while data := await reader.read(65536):
                if writer not in self._silent:
                    writer.write(data)

        def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            if self._refusing:
                writer.transport.abort()
            else:
                self._handlers.add(asyncio.create_task(handle(reader, writer)))

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            pg_reader, pg_writer = await asyncio.open_connection(host, port)
            self._to_postgres.add(pg_writer)
            try:
                await asyncio.gather(forward(reader, pg_writer), forward(pg_reader, writer))
            finally:
                pg_writer.transport.abort()
                writer.transport.abort()

        self._server = await asyncio.start_server(serve, "127.0.0.1", 0)

    def url_to(self, database: Database) -> str:
        address = urlsplit(PG_URL).netloc.split("@")[-1]
        return database.url.replace(address, f"127.0.0.1:{port_of(self._server)}")

    def failover(self) -> None:
        self._silent |= self._writers

    def lose_commands(self) -> None:
        """Swallow what goes to Postgres, and still forward what comes from it."""
        self._silent |= self._to_postgres

    def silence(self) -> None:
        self.failover()
        self._refusing = True

    def say_goodbye(self) -> None:
        """Send what a server that shuts down sends, some time before it closes."""
        fields = b"SFATAL\0C57P01\0Mterminating connection\0\0"
        for writer in self._writers - self._to_postgres:
            writer.write(b"E" + (len(fields) + 4).to_bytes(4) + fields)

    async def close(self) -> None:
        await asyncio.sleep(0.1)  # asyncpg's cancel request may still be arriving
        self._server.close()
        for handler in self._handlers:
            handler.cancel()
        await asyncio.gather(*self._handlers, return_exceptions=True)
        await asyncio.sleep(0)


@pytest.fixture
async def proxy() -> AsyncGenerator[SilentProxy]:
    proxy = SilentProxy()
    await proxy.start()
    yield proxy
    await close_pools()
    await proxy.close()


async def test_disconnect_does_not_wait_for_a_silent_server(
    database: Database, proxy: SilentProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("broadcaster._backends.postgres.RELEASE_TIMEOUT", 0.5)
    monkeypatch.setenv(LIMIT_VARIABLE, "1")
    broadcast = Broadcast(proxy.url_to(database))
    await broadcast.connect()
    proxy.silence()
    publishing = asyncio.create_task(broadcast.publish("chatroom", "lost"))
    await asyncio.sleep(0.1)
    await within(broadcast.disconnect())
    with pytest.raises(BroadcastDisconnected):
        await within(publishing)


@pytest.mark.parametrize("ending", [SilentProxy.silence, SilentProxy.failover])
async def test_nothing_waits_long_for_a_silent_server(
    database: Database,
    proxy: SilentProxy,
    monkeypatch: pytest.MonkeyPatch,
    ending: Callable[[SilentProxy], None],
) -> None:
    monkeypatch.setattr("broadcaster._backends.postgres.COMMAND_TIMEOUT", 1.0)
    async with (
        Broadcast(proxy.url_to(database)) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        async with broadcast.subscribe("left while silent"):
            ending(proxy)
            leaving_at = asyncio.get_running_loop().time()
        assert asyncio.get_running_loop().time() - leaving_at < 4
        publishing = [broadcast.publish("chatroom", str(number)) for number in range(3)]
        errors = await within(asyncio.gather(*publishing, return_exceptions=True))
        assert all(
            isinstance(error, (TimeoutError, asyncpg.InterfaceError, BroadcastDisconnected))
            for error in errors
        )
        with pytest.raises(Unsubscribed):
            await within(subscriber.get())


async def test_a_publish_that_gets_no_answer_says_so(
    database: Database, proxy: SilentProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("broadcaster._backends.postgres.COMMAND_TIMEOUT", 1.0)
    async with Broadcast(proxy.url_to(database)) as broadcast:
        proxy.silence()
        with pytest.raises(TimeoutError, match="Postgres did not answer within 1 s"):
            await within(broadcast.publish("chatroom", "lost"))


@pytest.mark.parametrize("publishes", [True, False])
async def test_a_silent_connection_is_not_followed_by_a_silent_idle_one(
    database: Database, proxy: SilentProxy, monkeypatch: pytest.MonkeyPatch, *, publishes: bool
) -> None:
    monkeypatch.setattr("broadcaster._backends.postgres.COMMAND_TIMEOUT", 1.0)
    monkeypatch.setattr("broadcaster._backends.postgres.RELEASE_TIMEOUT", 0.3)
    # asyncpg closes the idle connection in a task of its own, whose timeout nobody awaits.
    asyncio.get_running_loop().set_exception_handler(lambda _loop, _context: None)
    url = proxy.url_to(database)
    async with Broadcast(url) as broadcast:
        proxy.failover()
        if publishes:
            with pytest.raises(TimeoutError):
                await within(broadcast.publish("chatroom", "lost"))
    async with Broadcast(url) as one, Broadcast(url) as two:
        await within(one.publish("chatroom", "hello"))
        await within(two.publish("chatroom", "hello"))


async def test_a_publish_without_an_answer_gives_up_the_idle_connections_at_once(
    database: Database, proxy: SilentProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("broadcaster._backends.postgres.COMMAND_TIMEOUT", 1.0)
    monkeypatch.setattr("broadcaster._backends.postgres.RELEASE_TIMEOUT", 0.3)
    # asyncpg closes the idle connection in a task of its own, whose timeout nobody awaits.
    asyncio.get_running_loop().set_exception_handler(lambda _loop, _context: None)
    url = proxy.url_to(database)
    async with Broadcast(url) as broadcast:
        async with Broadcast(url):
            pass  # Leaves an idle connection in the pool.
        proxy.failover()
        with pytest.raises(TimeoutError):
            await within(broadcast.publish("chatroom", "lost"))
        async with Broadcast(url) as other:
            await within(other.publish("chatroom", "hello"))


@pytest.mark.parametrize("ending", [SilentProxy.silence, SilentProxy.failover])
async def test_a_quiet_subscriber_learns_that_the_server_went_silent(
    database: Database,
    proxy: SilentProxy,
    monkeypatch: pytest.MonkeyPatch,
    ending: Callable[[SilentProxy], None],
) -> None:
    monkeypatch.setattr("broadcaster._backends.postgres.COMMAND_TIMEOUT", 1.0)
    monkeypatch.setattr("broadcaster._backends.postgres.QUIET_SECONDS_BEFORE_CHECK", 0.1)
    async with (
        Broadcast(proxy.url_to(database)) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        ending(proxy)
        with pytest.raises(BroadcastDisconnected) as raised:
            await within(subscriber.get())
        assert isinstance(raised.value.__cause__, TimeoutError)


async def test_a_connection_that_a_check_gave_up_is_released_at_once(
    database: Database, proxy: SilentProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("broadcaster._backends.postgres.COMMAND_TIMEOUT", 1.0)
    monkeypatch.setattr("broadcaster._backends.postgres.QUIET_SECONDS_BEFORE_CHECK", 0.1)
    url = proxy.url_to(database)
    async with Broadcast(url) as broadcast, broadcast.subscribe("chatroom") as subscriber:
        proxy.failover()
        with pytest.raises(BroadcastDisconnected):
            await within(subscriber.get())
        await within(broadcast.disconnect(), 0.5)
    assert await within(_round_trip(url)) == ["hello"]


@pytest.mark.parametrize("checks", [True, False])
async def test_a_command_after_the_goodbye_of_the_server_ends_the_subscriber(
    database: Database, proxy: SilentProxy, monkeypatch: pytest.MonkeyPatch, *, checks: bool
) -> None:
    """asyncpg closes the connection then, without telling its termination listener."""
    if checks:
        monkeypatch.setattr("broadcaster._backends.postgres.QUIET_SECONDS_BEFORE_CHECK", 0.3)
    async with (
        Broadcast(proxy.url_to(database)) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        proxy.say_goodbye()
        await asyncio.sleep(0.1)
        if not checks:
            with pytest.raises((asyncpg.InterfaceError, BroadcastDisconnected)):
                await within(broadcast.publish("chatroom", "lost"))
        with pytest.raises(Unsubscribed):
            await within(subscriber.get())


async def test_a_message_that_arrives_during_a_failing_check_is_delivered(
    database: Database, proxy: SilentProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("broadcaster._backends.postgres.COMMAND_TIMEOUT", 1.0)
    monkeypatch.setattr("broadcaster._backends.postgres.QUIET_SECONDS_BEFORE_CHECK", 0.1)
    async with (
        Broadcast(database.url) as publisher,
        Broadcast(proxy.url_to(database)) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        proxy.lose_commands()
        await asyncio.sleep(0.5)
        await publisher.publish("chatroom", "one")
        await publisher.publish("chatroom", "two")
        assert await receive(subscriber, 2) == ["one", "two"]
        with pytest.raises((Unsubscribed, BroadcastDisconnected)):
            await within(subscriber.get())


async def test_checks_do_not_disturb_what_else_uses_the_connection(
    database: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("broadcaster._backends.postgres.QUIET_SECONDS_BEFORE_CHECK", 0.0)
    messages = [str(number) for number in range(200)]

    async def come_and_go() -> None:
        for _ in range(50):
            async with broadcast.subscribe("another"):
                await asyncio.sleep(0)

    async def publish(publisher: Broadcast, numbers: list[str]) -> None:
        for number in numbers:
            await publisher.publish("chatroom", number)
            await asyncio.sleep(0.001)

    async with (
        Broadcast(database.url) as other,
        Broadcast(database.url) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        await asyncio.gather(
            come_and_go(), publish(broadcast, messages[:100]), publish(other, messages[100:])
        )
        received = await receive(subscriber, 200)
    assert [number for number in received if int(number) < 100] == messages[:100]
    assert [number for number in received if int(number) >= 100] == messages[100:]
    assert not caplog.records


async def test_a_check_that_fails_on_a_live_server_does_not_end_the_subscriber(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("broadcaster._backends.postgres.QUIET_SECONDS_BEFORE_CHECK", 0.0)
    async with (
        Broadcast(database.url) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        for _ in range(100):
            await database.cancel_commands()
        await broadcast.publish("chatroom", "hello")
        assert await receive(subscriber, 1) == ["hello"]


async def test_a_connection_that_ends_around_a_check_ends_the_subscriber(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("broadcaster._backends.postgres.QUIET_SECONDS_BEFORE_CHECK", 0.0)
    for _ in range(20):
        async with (
            Broadcast(database.url) as broadcast,
            broadcast.subscribe("chatroom") as subscriber,
        ):
            await database.kill_connections()
            with pytest.raises(Unsubscribed):
                await within(subscriber.get())


async def test_only_a_quiet_connection_is_checked(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("broadcaster._backends.postgres.QUIET_SECONDS_BEFORE_CHECK", 0.5)
    async with (
        Broadcast(database.url) as publisher,
        Broadcast(database.url) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        backend = broadcast._backend
        assert isinstance(backend, PostgresBackend)
        assert backend._conn is not None
        listening = backend._conn.get_server_pid()
        for _ in range(20):
            await publisher.publish("chatroom", "hello")
            await asyncio.sleep(0.05)
        assert "LISTEN" in await database.last_command(listening)
        assert await receive(subscriber, 20) == ["hello"] * 20
        await asyncio.sleep(1)
        assert await database.last_command(listening) == "SELECT 1"


@pytest.mark.parametrize("turns", [1, 5, 8])
async def test_disconnect_lets_a_publish_in_progress_finish(
    database: Database, caplog: pytest.LogCaptureFixture, turns: int
) -> None:
    broadcast = Broadcast(database.url)
    await broadcast.connect()
    before = await database.connection_ids()
    publishing = [asyncio.create_task(broadcast.publish("chatroom", str(n))) for n in range(3)]
    for _ in range(turns):
        await asyncio.sleep(0)
    await within(broadcast.disconnect())
    first, *waiting = await within(asyncio.gather(*publishing, return_exceptions=True))
    assert first is None
    for result in waiting:
        assert result is None or isinstance(result, BroadcastDisconnected)
    assert await database.connection_ids() == before
    assert not caplog.records


async def test_a_broadcast_that_only_published_resets_its_connection_once(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    resets = 0
    reset = asyncpg.Connection.reset

    async def counted_reset(conn: asyncpg.Connection, *, timeout: float | None = None) -> None:  # noqa: ASYNC109 - the signature of asyncpg.
        nonlocal resets
        resets += 1
        await reset(conn, timeout=timeout)

    monkeypatch.setattr(asyncpg.Connection, "reset", counted_reset)
    async with Broadcast(database.url) as broadcast:
        await broadcast.publish("chatroom", "hello")
    assert resets == 1


async def test_disconnect_with_subscribers_gives_the_connection_back(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    broadcast = Broadcast(database.url)
    await broadcast.connect()
    before = await database.connection_ids()
    async with broadcast.subscribe("one") as one, broadcast.subscribe("two") as two:
        await broadcast.disconnect()
        for subscriber in (one, two):
            with pytest.raises(Unsubscribed):
                await within(subscriber.get())
    assert await database.connection_ids() == before
    assert not caplog.records


async def test_disconnect_without_a_connection_does_nothing(database: Database) -> None:
    backend = PostgresBackend(database.url)
    await backend.disconnect()
    await backend.connect()
    await backend.disconnect()
    await backend.disconnect()
    await database.wait_for_connection_count(2)


# --- channel names ---------------------------------------------------------------


async def test_a_channel_name_that_is_too_long_is_refused(database: Database) -> None:
    longest = "é" * 31 + "x"  # 63 bytes
    async with Broadcast(database.url) as broadcast:
        async with broadcast.subscribe(longest) as subscriber:
            await broadcast.publish(longest, "hello")
            assert await receive(subscriber, 1) == ["hello"]
        with pytest.raises(ValueError, match="at most 63 bytes"):
            async with broadcast.subscribe(longest + "x"):
                pass


# --- what Broadcast expects of the backend ------------------------------------------


async def test_a_failed_connect_tries_the_server_once_and_can_be_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    attempts: list[object] = []
    create_pool = asyncpg.create_pool

    def counted_create_pool(dsn: str, **options: object) -> object:
        attempts.append(dsn)
        return create_pool(dsn, **options)

    monkeypatch.setattr(asyncpg, "create_pool", counted_create_pool)
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    broadcast = Broadcast(f"postgres://user@127.0.0.1:{port}/db")
    for expected_attempts in (1, 2):
        with pytest.raises(ConnectionRefusedError):
            await broadcast.connect()
        await broadcast.disconnect()
        assert len(attempts) == expected_attempts
    assert not caplog.records


async def test_a_cancelled_connect_gives_up_its_place(
    database: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(LIMIT_VARIABLE, "1")
    async with Broadcast(database.url):
        waiting = asyncio.create_task(Broadcast(database.url).connect())
        await asyncio.sleep(0.1)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    assert await within(_round_trip(database.url)) == ["hello"]
    assert not caplog.records


async def test_disconnect_releases_to_the_pool_the_connection_came_from(database: Database) -> None:
    backend = PostgresBackend(database.url)
    await backend.connect()
    ((_, shared),) = PostgresBackend._pools.items()
    PostgresBackend._pools.clear()
    assert shared.pool is not None
    try:
        assert shared.pool.get_idle_size() == 1
        await backend.disconnect()
        assert shared.pool.get_idle_size() == 2
        assert not PostgresBackend._pools
    finally:
        shared.pool.terminate()
        await asyncio.sleep(0)


async def test_next_published_ends_with_a_connection_that_never_subscribed(
    database: Database,
) -> None:
    backend = PostgresBackend(database.url)
    await backend.connect()
    next_published = asyncio.create_task(backend.next_published())
    await asyncio.sleep(0)
    await database.kill_connections()
    assert await within(next_published) is None
    await backend.disconnect()


async def test_a_broadcast_connects_again_after_it_lost_its_connection(database: Database) -> None:
    broadcast = Broadcast(database.url)
    await broadcast.connect()
    async with broadcast.subscribe("chatroom") as subscriber:
        await database.kill_connections()
        with pytest.raises(Unsubscribed):
            await within(subscriber.get())
    with pytest.raises(BroadcastDisconnected):
        await broadcast.publish("chatroom", "lost")
    await broadcast.connect()
    async with broadcast.subscribe("chatroom") as subscriber:
        await broadcast.publish("chatroom", "hello")
        assert await receive(subscriber, 1) == ["hello"]
    await broadcast.disconnect()


async def test_publishing_alone_says_that_the_connection_is_lost(database: Database) -> None:
    broadcast = Broadcast(database.url)
    await broadcast.connect()
    await broadcast.publish("chatroom", "before")
    assert broadcast._connection is not None
    listener = broadcast._connection.listener_task
    assert listener is not None
    await database.kill_connections()
    await within(asyncio.wait({listener}))
    with pytest.raises(BroadcastDisconnected, match="connect again") as raised:
        await broadcast.publish("chatroom", "lost")
    assert isinstance(raised.value.__cause__, asyncpg.InterfaceError)
    await broadcast.connect()
    await broadcast.publish("chatroom", "after")
    await broadcast.disconnect()


async def test_a_lost_connection_is_not_followed_by_an_older_idle_one(database: Database) -> None:
    """The idle ones may be ending too, and the pool notices that late."""
    backend = PostgresBackend(database.url)
    await backend.connect()
    before = await database.connection_ids()
    assert backend._conn is not None
    await database.kill_connection(backend._conn.get_server_pid())
    assert await within(backend.next_published()) is None
    await backend.disconnect()
    await backend.connect()
    assert backend._conn.get_server_pid() not in before
    await backend.disconnect()


async def test_leaving_a_subscription_while_the_connection_ends(database: Database) -> None:
    for _ in range(10):
        async with Broadcast(database.url) as broadcast, broadcast.subscribe("chatroom"):
            await database.kill_connections()
        await close_pools()
