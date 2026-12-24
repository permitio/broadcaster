"""Many publishes at the same time, against a Redis that the test slows down or cuts off."""

import asyncio
import contextlib
import socket
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest
from redis.asyncio import Connection
from redis.exceptions import TimeoutError as RedisTimeoutError

from broadcaster import Broadcast, BroadcastDisconnected
from broadcaster._backends import redis as redis_backend
from tests.helpers import within

CHUNK = 65536
# More than the buffers of a connection hold: Linux gives the sender up to 4 MiB.
LARGE = 8_000_000


class SlowRedis:
    """Records the start of every message, for each connection, and answers when it may."""

    def __init__(self) -> None:
        self.received: list[list[str]] = []
        self.may_answer = asyncio.Event()
        self.may_answer.set()
        self.may_read = asyncio.Event()
        self.may_read.set()
        self.seconds_per_chunk = 0.0
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> None:
        listener = socket.create_server(("127.0.0.1", 0))
        # Otherwise Linux may let the buffer grow until a large message fits.
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, CHUNK)
        self._server = await asyncio.start_server(self._serve, sock=listener)
        self.url = f"redis://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    def cut_connections(self) -> None:
        for writer in self._writers:
            writer.transport.abort()

    async def close(self) -> None:
        self._server.close()
        self.cut_connections()
        await asyncio.sleep(0)

    async def has_received(self, count: int) -> None:
        for _ in range(1000):
            if sum(map(len, self.received)) >= count:
                return
            await asyncio.sleep(0.005)
        raise AssertionError(f"Redis did not receive {count} messages")

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        published: list[str] = []
        self.received.append(published)
        answering = asyncio.create_task(self._answer(published, writer))
        try:
            while line := await reader.readline():
                command = [await self._argument(reader) for _ in range(int(line[1:]))]
                if command[0] == "PUBLISH":
                    published.append(command[2])
                else:
                    writer.write(b"+OK\r\n")
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            answering.cancel()

    async def _argument(self, reader: asyncio.StreamReader) -> str:
        left = int((await reader.readline())[1:]) + 2
        start = b""
        while left:
            await self.may_read.wait()
            chunk = await reader.readexactly(min(left, CHUNK))
            start = start or chunk[:10]
            left -= len(chunk)
            if len(chunk) == CHUNK:
                await asyncio.sleep(self.seconds_per_chunk)
        return start.decode().strip()

    async def _answer(self, published: list[str], writer: asyncio.StreamWriter) -> None:
        answered = 0
        while True:
            await self.may_answer.wait()
            writer.write(b":1\r\n" * (len(published) - answered))
            answered = len(published)
            await asyncio.sleep(0.005)


@asynccontextmanager
async def slow_redis() -> AsyncGenerator[SlowRedis]:
    server = SlowRedis()
    await server.start()
    try:
        yield server
    finally:
        await server.close()


def _publish_all(broadcast: Broadcast, messages: list[str]) -> list[asyncio.Task[None]]:
    return [asyncio.create_task(broadcast.publish("chatroom", text)) for text in messages]


async def test_messages_keep_their_order_when_a_lost_connection_is_replaced() -> None:
    messages = ["0", "1", "2" + "x" * LARGE, "3", "4"]
    async with slow_redis() as server, Broadcast(server.url) as broadcast:
        server.may_answer.clear()
        publishing = _publish_all(broadcast, messages[:2])
        await server.has_received(2)
        server.may_read.clear()
        publishing += _publish_all(broadcast, messages[2:])
        await asyncio.sleep(0.1)

        server.cut_connections()
        server.may_read.set()
        server.may_answer.set()

        await within(asyncio.gather(*publishing))
        assert [text[0] for text in server.received[1]] == ["0", "1", "2", "3", "4"]


async def test_the_time_limit_leaves_out_the_wait_behind_large_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(redis_backend, "PUBLISH_TIMEOUT_SECONDS", 0.8)
    messages = [str(number) + "x" * LARGE for number in range(6)] + ["6", "7"]
    async with slow_redis() as server, Broadcast(server.url) as broadcast:
        server.seconds_per_chunk = 0.3 / (LARGE / CHUNK)
        started = asyncio.get_running_loop().time()
        await within(asyncio.gather(*_publish_all(broadcast, messages)), 20)
        assert asyncio.get_running_loop().time() - started > 0.8
        assert [[text[0] for text in published] for published in server.received] == [
            ["0", "1", "2", "3", "4", "5", "6", "7"]
        ]


async def test_a_redis_that_does_not_answer_gets_a_limited_number_of_messages() -> None:
    messages = [str(number) for number in range(3000)]
    async with slow_redis() as server, Broadcast(server.url) as broadcast:
        server.may_answer.clear()
        publishing = _publish_all(broadcast, messages)
        await server.has_received(1000)
        await asyncio.sleep(0.2)
        assert len(server.received[0]) == 1000

        server.may_answer.set()
        await within(asyncio.gather(*publishing))
        assert server.received == [messages]


async def test_a_silent_redis_fails_the_waiting_publishes_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(redis_backend, "PUBLISH_TIMEOUT_SECONDS", 0.3)
    async with slow_redis() as server, Broadcast(server.url) as broadcast:
        server.may_answer.clear()
        publishing = _publish_all(broadcast, [str(number) for number in range(3000)])
        results = await within(asyncio.gather(*publishing, return_exceptions=True), 2)
        assert {type(result) for result in results} == {RedisTimeoutError}

        server.may_answer.set()
        await within(broadcast.publish("chatroom", "after"))
        assert server.received[-1] == ["after"]


async def test_a_publish_that_waits_too_long_for_its_turn_leaves_the_others_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with slow_redis() as server, Broadcast(server.url) as broadcast:
        server.may_read.clear()
        large = asyncio.create_task(broadcast.publish("chatroom", "0" + "x" * LARGE))
        await asyncio.sleep(0.1)
        monkeypatch.setattr(redis_backend, "PUBLISH_TOTAL_SECONDS", 0.2)
        waiting = asyncio.create_task(broadcast.publish("chatroom", "1"))
        with pytest.raises(RedisTimeoutError):
            await within(waiting, 1)
        monkeypatch.setattr(redis_backend, "PUBLISH_TOTAL_SECONDS", 5)
        server.may_read.set()
        await within(large)
        await within(broadcast.publish("chatroom", "2"))
        assert [[text[0] for text in published] for published in server.received] == [["0", "2"]]


async def test_a_message_that_cannot_be_sent_opens_no_other_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(redis_backend, "PUBLISH_TIMEOUT_SECONDS", 0.2)
    async with slow_redis() as server, Broadcast(server.url) as broadcast:
        server.may_read.clear()
        with pytest.raises(RedisTimeoutError):
            await within(broadcast.publish("chatroom", "0" + "x" * LARGE))
        await asyncio.sleep(0.1)
        assert len(server.received) == 1


async def test_disconnect_ends_a_connection_attempt_that_misses_its_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As asyncio.wait_for() of Python 3.11 does when its result comes at the same time."""
    open_connection = redis_backend._open
    connecting = asyncio.Event()

    async def open_in_spite_of_it(connection: Connection) -> None:
        connecting.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(5)
        await open_connection(connection)

    async with slow_redis() as server:
        broadcast = Broadcast(server.url)
        await broadcast.connect()
        monkeypatch.setattr(redis_backend, "_open", open_in_spite_of_it)
        server.cut_connections()
        publishing = asyncio.create_task(broadcast.publish("chatroom", "late"))
        await within(connecting.wait())
        await within(broadcast.disconnect(), 2)
        with pytest.raises(BroadcastDisconnected):
            await within(publishing)
        assert server.received[1:] == [[]]


async def test_a_publish_that_is_cancelled_before_its_turn_is_not_sent() -> None:
    async with slow_redis() as server, Broadcast(server.url) as broadcast:
        server.may_read.clear()
        large, cancelled, last = _publish_all(broadcast, ["0" + "x" * LARGE, "1", "2"])
        await asyncio.sleep(0.1)
        cancelled.cancel()
        server.may_read.set()
        await within(asyncio.gather(large, last))
        assert [text[0] for text in server.received[0]] == ["0", "2"]
