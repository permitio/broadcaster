"""The Redis backend against a real Redis whose connections get lost."""

import asyncio
import contextlib
import errno
import logging
import socket
import time
from collections.abc import Iterator
from importlib import metadata
from typing import Any

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoPermissionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from broadcaster import Broadcast, BroadcastDisconnected, Event
from broadcaster._backends import redis as redis_backend
from broadcaster._backends._keepalive import tcp_keepalive_options
from broadcaster._backends.base import override
from broadcaster._base import Subscriber, Unsubscribed
from tests.helpers import distant, receive, within
from tests.redis_server import RedisServer, free_port, run_redis

pytestmark = [pytest.mark.integration, pytest.mark.redis]

REQUIREPASS = "broadcaster-test"


@pytest.fixture(scope="module")
def shared_server() -> Iterator[RedisServer]:
    with run_redis() as server:
        yield server


@pytest.fixture
def server(shared_server: RedisServer) -> Iterator[RedisServer]:
    yield shared_server
    assert shared_server.client_count("normal") == 0, "a test left a connection open"
    assert shared_server.client_count("pubsub") == 0, "a test left a subscriber open"


@pytest.fixture(params=[None, REQUIREPASS], ids=["no password", "password"])
def password(server: RedisServer, request: pytest.FixtureRequest) -> Iterator[str | None]:
    password = request.param
    if not isinstance(password, str):
        yield None
        return
    server.cli("CONFIG", "SET", "requirepass", password)
    try:
        yield password
    finally:
        server.cli("CONFIG", "SET", "requirepass", "", password=password)


async def _assert_ends(subscriber: Subscriber) -> None:
    with pytest.raises(Unsubscribed):
        await within(subscriber.get())


async def _assert_works(url: str) -> None:
    async with Broadcast(url) as broadcast, broadcast.subscribe("chatroom") as subscriber:
        await broadcast.publish("chatroom", "hello")
        assert await receive(subscriber, 1) == ["hello"]


async def test_killed_subscriber_connection_ends_every_subscriber(
    server: RedisServer, password: str | None
) -> None:
    url = f"redis://:{password}@localhost:{server.port}" if password is not None else server.url
    async with (
        Broadcast(url) as broadcast,
        broadcast.subscribe("one") as one,
        broadcast.subscribe("two") as two,
    ):
        await broadcast.publish("one", "before")
        assert await receive(one, 1) == ["before"]

        killed = server.cli("CLIENT", "KILL", "TYPE", "pubsub", password=password)
        assert int(killed) == 1

        await _assert_ends(one)
        await _assert_ends(two)
        assert await broadcast._backend.next_published() is None

    await _assert_works(url)


async def test_a_connection_lost_during_unsubscribe_keeps_the_callers_exception(
    server: RedisServer,
) -> None:
    async with Broadcast(server.url) as broadcast, broadcast.subscribe("other") as other:
        with pytest.raises(RuntimeError, match="application error"):  # noqa: PT012
            async with broadcast.subscribe("chatroom"):
                server.cli("CLIENT", "KILL", "TYPE", "pubsub")
                raise RuntimeError("application error")
        await _assert_ends(other)


async def test_lost_subscriber_connection_is_not_reopened(server: RedisServer) -> None:
    async with (
        Broadcast(server.url) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        server.cli("CLIENT", "KILL", "TYPE", "pubsub")
        await _assert_ends(subscriber)

        with pytest.raises(RedisConnectionError):
            await broadcast._backend.subscribe("other")
        assert server.client_count("pubsub") == 0


async def test_restart_ends_the_subscriber_and_publishing_recovers() -> None:
    with run_redis() as server:
        async with Broadcast(server.url) as publishing:
            await publishing.publish("chatroom", "before")
            async with (
                Broadcast(server.url) as listening,
                listening.subscribe("chatroom") as subscriber,
            ):
                server.stop()
                await _assert_ends(subscriber)
                with pytest.raises(RedisConnectionError):
                    await within(publishing.publish("chatroom", "nobody is there"))
                server.start()

            async with (
                Broadcast(server.url) as listening,
                listening.subscribe("chatroom") as subscriber,
            ):
                await publishing.publish("chatroom", "after")
                assert await receive(subscriber, 1) == ["after"]


async def test_a_lost_connection_ends_a_subscribe_that_waits_for_its_answer() -> None:
    async def subscribe() -> None:
        async with broadcast.subscribe("waiting"):
            pass

    with run_redis() as server:
        async with Broadcast(server.url) as broadcast, broadcast.subscribe("chatroom") as other:
            server.pause()
            subscribing = asyncio.create_task(subscribe())
            await asyncio.sleep(0.2)
            server.kill()
            # Long before the time limit of a SUBSCRIBE.
            with pytest.raises((BroadcastDisconnected, RedisConnectionError)):
                await within(subscribing)
            await _assert_ends(other)


async def test_silent_redis_ends_the_subscriber(
    server: RedisServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redis_backend, "PING_INTERVAL_SECONDS", 0.3)
    monkeypatch.setattr(redis_backend, "PING_TIMEOUT_SECONDS", 0.3)
    async with (
        Broadcast(server.url) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        server.pause()
        try:
            await _assert_ends(subscriber)
        finally:
            server.unpause()


async def test_quiet_subscriber_stays_subscribed(
    server: RedisServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redis_backend, "PING_INTERVAL_SECONDS", 0.05)
    async with Broadcast(server.url) as broadcast:
        async with broadcast.subscribe("chatroom") as subscriber:
            await asyncio.sleep(0.5)
            await broadcast.publish("chatroom", "still here")
            assert await receive(subscriber, 1) == ["still here"]
        # Outside of pub/sub mode Redis answers PING in another form.
        await asyncio.sleep(0.5)
        async with broadcast.subscribe("chatroom") as subscriber:
            await broadcast.publish("chatroom", "again")
            assert await receive(subscriber, 1) == ["again"]


async def test_connection_lost_without_subscribers_is_opened_again(server: RedisServer) -> None:
    async with Broadcast(server.url) as broadcast:
        async with broadcast.subscribe("chatroom"):
            pass
        while server.client_count("pubsub"):  # noqa: ASYNC110 - Redis sends no event for it.
            await asyncio.sleep(0.05)
        server.cli("CLIENT", "KILL", "TYPE", "normal")
        await asyncio.sleep(0.2)

        async with broadcast.subscribe("chatroom") as subscriber:
            await broadcast.publish("chatroom", "hello")
            assert await receive(subscriber, 1) == ["hello"]


async def test_publish_only_broadcast_opens_no_subscriber_connection(
    server: RedisServer,
) -> None:
    async with Broadcast(server.url) as broadcast:
        await broadcast.publish("chatroom", "hello")
        assert server.client_count("normal") == 1
        assert server.client_count("pubsub") == 0


async def test_publish_reconnects_a_dead_idle_connection(server: RedisServer) -> None:
    async with (
        Broadcast(server.url) as listening,
        Broadcast(server.url) as publishing,
        listening.subscribe("chatroom") as subscriber,
    ):
        await publishing.publish("chatroom", "before")
        assert await receive(subscriber, 1) == ["before"]

        assert int(server.cli("CLIENT", "KILL", "TYPE", "normal")) == 2

        await publishing.publish("chatroom", "after")
        assert await receive(subscriber, 1) == ["after"]


async def test_publish_to_a_silent_redis_times_out_then_recovers(
    server: RedisServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redis_backend, "PUBLISH_TIMEOUT_SECONDS", 0.3)
    async with Broadcast(server.url) as broadcast:
        server.pause()
        try:
            with pytest.raises(RedisTimeoutError):
                await broadcast.publish("chatroom", "lost")
        finally:
            server.unpause()
        monkeypatch.setattr(redis_backend, "PUBLISH_TIMEOUT_SECONDS", 5)
        await broadcast.publish("chatroom", "after")


async def test_disconnect_ends_every_publish_and_opens_nothing_again(server: RedisServer) -> None:
    broadcast = Broadcast(server.url)
    await broadcast.connect()
    server.pause()
    try:
        publishing = [asyncio.create_task(broadcast.publish("chatroom", "lost")) for _ in range(3)]
        await asyncio.sleep(0.2)
        await within(broadcast.disconnect())
        results = await within(asyncio.gather(*publishing, return_exceptions=True))
    finally:
        server.unpause()
    assert [type(result) for result in results] == [BroadcastDisconnected] * 3


async def test_disconnect_lets_a_publish_in_progress_finish(
    server: RedisServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redis_backend, "CLOSE_TIMEOUT_SECONDS", 5)
    async with Broadcast(server.url) as listening, listening.subscribe("chatroom") as subscriber:
        broadcast = Broadcast(server.url)
        await broadcast.connect()
        server.pause()
        try:
            publishing = [
                asyncio.create_task(broadcast.publish("chatroom", str(n))) for n in range(3)
            ]
            await asyncio.sleep(0.1)
            disconnecting = asyncio.create_task(broadcast.disconnect())
            await asyncio.sleep(0.1)
        finally:
            server.unpause()
        await within(disconnecting)
        results = await within(asyncio.gather(*publishing, return_exceptions=True))
        assert results == [None] * 3
        assert await receive(subscriber, 3) == ["0", "1", "2"]


async def test_disconnect_while_a_publish_connects_again(
    server: RedisServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redis_backend, "CLOSE_TIMEOUT_SECONDS", 0.1)
    open_connection = asyncio.open_connection
    connecting, gate = asyncio.Event(), asyncio.Event()

    async def slow_open_connection(
        **options: Any,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        connecting.set()
        await gate.wait()
        return await open_connection(**options)

    broadcast = Broadcast(server.url)
    await broadcast.connect()
    monkeypatch.setattr(asyncio, "open_connection", slow_open_connection)
    server.cli("CLIENT", "KILL", "TYPE", "normal")
    publishing = asyncio.create_task(broadcast.publish("chatroom", "late"))
    await within(connecting.wait())
    await within(broadcast.disconnect())
    gate.set()
    with pytest.raises(BroadcastDisconnected):
        await within(publishing)
    # The server fixture checks that no connection is left.


async def test_disconnect_while_the_first_subscribe_connects(server: RedisServer) -> None:
    broadcast = Broadcast(server.url)
    await broadcast.connect()

    async def subscribe() -> None:
        async with broadcast.subscribe("chatroom"):
            pass

    server.pause()
    try:
        subscribing = asyncio.create_task(subscribe())
        await asyncio.sleep(0.2)
        await within(broadcast.disconnect())
        with pytest.raises(BroadcastDisconnected):
            await within(subscribing)
    finally:
        server.unpause()


async def test_a_cancelled_subscribe_leaves_no_subscription(server: RedisServer) -> None:
    async def subscribe() -> None:
        async with broadcast.subscribe("cancelled"):
            pass

    async with Broadcast(server.url) as broadcast, broadcast.subscribe("other"):
        server.pause()
        try:
            subscribing = asyncio.create_task(subscribe())
            await asyncio.sleep(0.2)
            subscribing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await within(subscribing)
        finally:
            server.unpause()
        # Redis answers in order, so it has seen the commands before this one.
        async with broadcast.subscribe("next"):
            channels = server.cli("PUBSUB", "CHANNELS").split()
    assert sorted(channels) == ["next", "other"]


async def test_a_subscribe_that_redis_refuses_after_it_was_cancelled(server: RedisServer) -> None:
    async def subscribe() -> None:
        async with broadcast.subscribe("forbidden"):
            pass

    async with Broadcast(server.url) as broadcast, broadcast.subscribe("allowed") as subscriber:
        server.cli("ACL", "SETUSER", "default", "resetchannels", "&allowed")
        try:
            server.pause()
            try:
                subscribing = asyncio.create_task(subscribe())
                await asyncio.sleep(0.2)
                subscribing.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await within(subscribing)
            finally:
                server.unpause()
            # The refusal that nobody waits for must not end the other subscriber.
            await broadcast.publish("allowed", "still here")
            assert await receive(subscriber, 1) == ["still here"]
            with pytest.raises(NoPermissionError):
                await within(subscribe())
        finally:
            server.cli("ACL", "SETUSER", "default", "allchannels")


async def test_a_subscribe_that_a_silent_redis_does_not_confirm(
    server: RedisServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redis_backend, "SUBSCRIBE_TIMEOUT_SECONDS", 0.3)
    async with Broadcast(server.url) as broadcast, broadcast.subscribe("other") as other:
        server.pause()
        try:
            with pytest.raises(RedisTimeoutError, match="confirm a SUBSCRIBE within"):
                async with broadcast.subscribe("chatroom"):
                    pass
        finally:
            server.unpause()
        async with broadcast.subscribe("chatroom") as subscriber:
            await broadcast.publish("chatroom", "confirmed")
            await broadcast.publish("other", "hello")
            assert await receive(subscriber, 1) == ["confirmed"]
            assert await receive(other, 1) == ["hello"]


async def test_connections_the_kernel_gives_up_on(
    server: RedisServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    transports: list[Any] = []
    open_connection = asyncio.open_connection

    async def recording_open_connection(
        **options: Any,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await open_connection(**options)
        transports.append(writer.transport)
        return reader, writer

    def fail_like_unanswered_keepalive_probes(transport: Any) -> None:  # noqa: ANN401
        transport._force_close(TimeoutError(errno.ETIMEDOUT, "Operation timed out"))

    monkeypatch.setattr(asyncio, "open_connection", recording_open_connection)
    async with (
        Broadcast(server.url) as publishing,
        Broadcast(server.url) as listening,
        listening.subscribe("chatroom") as subscriber,
    ):
        publisher_transport, _, subscriber_transport = transports

        fail_like_unanswered_keepalive_probes(publisher_transport)
        await asyncio.sleep(0.1)
        await publishing.publish("chatroom", "after")
        assert await receive(subscriber, 1) == ["after"]

        fail_like_unanswered_keepalive_probes(subscriber_transport)
        await _assert_ends(subscriber)


async def test_concurrent_publishes_arrive_in_order(server: RedisServer) -> None:
    messages = [str(number) for number in range(200)]
    async with (
        Broadcast(server.url) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        await asyncio.gather(*[broadcast.publish("chatroom", text) for text in messages])
        assert await receive(subscriber, len(messages)) == messages


async def test_a_burst_of_publishes_does_not_wait_for_one_reply_at_a_time(
    server: RedisServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redis_backend, "PUBLISH_TIMEOUT_SECONDS", 2)
    messages = [str(number) for number in range(200)]
    async with (
        Broadcast(server.url) as listening,
        listening.subscribe("chatroom") as subscriber,
        distant(server.port) as distant_port,
        Broadcast(f"redis://127.0.0.1:{distant_port}") as publishing,
    ):
        await asyncio.gather(*[publishing.publish("chatroom", text) for text in messages])
        assert await receive(subscriber, len(messages)) == messages


async def test_a_refused_publish_leaves_the_others_working(server: RedisServer) -> None:
    async with Broadcast(server.url) as broadcast, broadcast.subscribe("allowed") as subscriber:
        server.cli("ACL", "SETUSER", "default", "resetchannels", "&allowed")
        try:
            results = await asyncio.gather(
                broadcast.publish("allowed", "one"),
                broadcast.publish("forbidden", "refused"),
                broadcast.publish("allowed", "two"),
                return_exceptions=True,
            )
        finally:
            server.cli("ACL", "SETUSER", "default", "allchannels")
        assert [type(result) for result in results] == [type(None), NoPermissionError, type(None)]
        assert await receive(subscriber, 2) == ["one", "two"]


async def test_a_cancelled_publish_keeps_the_replies_of_the_others_in_step(
    server: RedisServer,
) -> None:
    async with Broadcast(server.url) as broadcast, broadcast.subscribe("allowed") as subscriber:
        server.cli("ACL", "SETUSER", "default", "resetchannels", "&allowed")
        try:
            server.pause()
            try:
                cancelled = asyncio.create_task(broadcast.publish("allowed", "cancelled"))
                refused = asyncio.create_task(broadcast.publish("forbidden", "refused"))
                await asyncio.sleep(0.1)
                cancelled.cancel()
            finally:
                server.unpause()
            await within(broadcast.publish("allowed", "after"))
            with pytest.raises(NoPermissionError):
                await within(refused)
        finally:
            server.cli("ACL", "SETUSER", "default", "allchannels")
        assert await receive(subscriber, 2) == ["cancelled", "after"]


async def test_publishing_recovers_from_a_silent_redis_when_callers_give_up_first(
    server: RedisServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redis_backend, "PUBLISH_TIMEOUT_SECONDS", 0.4)
    async with (
        distant(server.port, delay=0) as distant_port,
        Broadcast(f"redis://127.0.0.1:{distant_port}") as broadcast,
    ):
        backend = broadcast._backend
        assert isinstance(backend, redis_backend.RedisBackend)
        assert backend._publisher is not None
        before = backend._publisher._connection
        server.pause()
        try:
            with pytest.raises(TimeoutError):
                await within(broadcast.publish("chatroom", "lost"), 0.1)
            await asyncio.sleep(1)
        finally:
            server.unpause()
        await broadcast.publish("chatroom", "after")
        assert backend._publisher._connection is not before


async def test_subscribe_returns_once_redis_confirmed(server: RedisServer) -> None:
    async with Broadcast(server.url) as broadcast:
        for number in range(10):
            async with broadcast.subscribe(f"room-{number}"):
                counts = server.cli("PUBSUB", "NUMSUB", f"room-{number}").split()
                assert counts == [f"room-{number}", "1"]


async def test_concurrent_first_subscribes_share_one_connection(server: RedisServer) -> None:
    async with Broadcast(server.url) as broadcast:
        backend = broadcast._backend
        await asyncio.gather(*[backend.subscribe(f"room-{number}") for number in range(20)])
        assert server.client_count("pubsub") == 1
        assert server.cli("PUBSUB", "CHANNELS").count("room-") == 20


async def test_refused_subscribe_raises_and_leaves_the_rest_working(server: RedisServer) -> None:
    async with Broadcast(server.url) as broadcast, broadcast.subscribe("allowed") as subscriber:
        server.cli("ACL", "SETUSER", "default", "resetchannels", "&allowed")
        try:
            with pytest.raises(NoPermissionError):
                async with broadcast.subscribe("forbidden"):
                    pass
        finally:
            server.cli("ACL", "SETUSER", "default", "allchannels")
        await broadcast.publish("allowed", "hello")
        assert await receive(subscriber, 1) == ["hello"]


async def test_leaving_one_channel_keeps_the_other(server: RedisServer) -> None:
    async with Broadcast(server.url) as broadcast, broadcast.subscribe("stay") as stay:
        async with broadcast.subscribe("leave"):
            pass
        await broadcast.publish("leave", "nobody listens")
        await broadcast.publish("stay", "hello")
        assert await receive(stay, 1) == ["hello"]


async def test_message_that_is_not_text_is_skipped(server: RedisServer) -> None:
    async with (
        Broadcast(server.url) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        await broadcast.publish("chatroom", b"\xff\xfe")  # ty: ignore[invalid-argument-type]  # no text on purpose.
        await broadcast.publish("chatroom", "héllo")
        assert await receive(subscriber, 1) == ["héllo"]


async def test_connect_fails_when_nothing_listens() -> None:
    backend = redis_backend.RedisBackend(f"redis://127.0.0.1:{free_port()}")
    with pytest.raises(RedisConnectionError):
        await backend.connect()
    await backend.disconnect()


async def test_disconnect_without_connect() -> None:
    await redis_backend.RedisBackend("redis://localhost").disconnect()


async def test_disconnect_after_a_cancelled_connect(server: RedisServer) -> None:
    backend = redis_backend.RedisBackend(server.url)
    server.pause()
    try:
        connecting = asyncio.create_task(backend.connect())
        await asyncio.sleep(0.2)
        assert not connecting.done()
        connecting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await connecting
        await backend.disconnect()
    finally:
        server.unpause()


async def test_a_refused_subscribe_leaves_the_rest_working(server: RedisServer) -> None:
    async with Broadcast(server.url) as broadcast, broadcast.subscribe("first"):
        with pytest.raises(UnicodeEncodeError):
            async with broadcast.subscribe("\ud800"):
                pass
        subscribing = broadcast.subscribe("chatroom")
        subscriber = await within(subscribing.__aenter__())
        await broadcast.publish("chatroom", "hello")
        assert await receive(subscriber, 1) == ["hello"]
        await subscribing.__aexit__(None, None, None)


async def test_blocked_event_loop_does_not_end_the_subscriber(
    server: RedisServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redis_backend, "PING_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(redis_backend, "PING_TIMEOUT_SECONDS", 0.05)
    async with (
        Broadcast(server.url) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        for _ in range(20):
            time.sleep(0.1)  # noqa: ASYNC251 - as a busy application does.
            await asyncio.sleep(0)
        await broadcast.publish("chatroom", "still here")
        assert await receive(subscriber, 1) == ["still here"]


@pytest.mark.parametrize("stalls", [False, True])
async def test_message_that_takes_longer_than_the_ping_timeout(
    server: RedisServer, monkeypatch: pytest.MonkeyPatch, *, stalls: bool
) -> None:
    monkeypatch.setattr(redis_backend, "PING_INTERVAL_SECONDS", 0.2)
    monkeypatch.setattr(redis_backend, "PING_TIMEOUT_SECONDS", 0.2)
    message = "x" * 100_000
    stalled = asyncio.Event()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        redis_reader, redis_writer = await asyncio.open_connection("localhost", server.port)

        async def send_slowly() -> None:
            sent = 0
            while data := await redis_reader.read(5_000):
                writer.write(data)
                sent += len(data)
                if stalls and sent > len(message) / 2:
                    await stalled.wait()
                # The 100 kB take about a second.
                await asyncio.sleep(len(data) / len(message))

        async def forward() -> None:
            # The subscriber may leave with something unread, which resets the connection.
            with contextlib.suppress(ConnectionError):
                while data := await reader.read(5_000):
                    redis_writer.write(data)
            redis_writer.close()

        await asyncio.gather(forward(), send_slowly())
        writer.close()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as proxy:
        port = proxy.sockets[0].getsockname()[1]
        async with (
            Broadcast(server.url) as sender,
            Broadcast(f"redis://127.0.0.1:{port}") as broadcast,
            broadcast.subscribe("chatroom") as subscriber,
        ):
            await sender.publish("chatroom", message)
            if stalls:
                await _assert_ends(subscriber)
            else:
                assert await receive(subscriber, 1) == [message]
        stalled.set()


async def test_subscriber_works_when_redis_py_renames_its_stream(
    server: RedisServer, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class RenamedStream:
        def __init__(self, connection: Any) -> None:  # noqa: ANN401
            self._connection = connection

        def __getattr__(self, name: str) -> Any:  # noqa: ANN401
            if name == "_reader":
                raise AttributeError(name)
            return getattr(self._connection, name)

    new_connection = redis_backend.RedisBackend._new_connection
    monkeypatch.setattr(
        redis_backend.RedisBackend,
        "_new_connection",
        lambda backend: RenamedStream(new_connection(backend)),
    )
    monkeypatch.setattr(redis_backend, "PING_INTERVAL_SECONDS", 0.1)
    monkeypatch.setattr(redis_backend, "PING_TIMEOUT_SECONDS", 0.3)
    caplog.set_level(logging.DEBUG, logger=redis_backend.__name__)
    async with (
        Broadcast(server.url) as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        await asyncio.sleep(0.5)
        await broadcast.publish("chatroom", "still here")
        assert await receive(subscriber, 1) == ["still here"]
        assert [r.levelname for r in caplog.records if "large message" in r.message] == ["DEBUG"]
        server.pause()
        try:
            await _assert_ends(subscriber)
        finally:
            server.unpause()


@pytest.mark.parametrize("ends_with", ["timeout", "disconnect"])
async def test_message_that_cannot_be_sent_does_not_keep_the_socket(
    monkeypatch: pytest.MonkeyPatch, ends_with: str
) -> None:
    monkeypatch.setattr(redis_backend, "CLOSE_TIMEOUT_SECONDS", 0.2)
    if ends_with == "timeout":
        monkeypatch.setattr(redis_backend, "PUBLISH_TIMEOUT_SECONDS", 0.3)
    read_again = asyncio.Event()
    arrived = asyncio.Future[int]()

    async def stop_reading(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(65536)
        # The answers to the two CLIENT SETINFO that redis-py starts with.
        writer.write(b"+OK\r\n+OK\r\n")
        await read_again.wait()
        size = 0
        with contextlib.suppress(ConnectionError):
            while data := await reader.read(65536):
                size += len(data)
        arrived.set_result(size)
        writer.close()

    message = "x" * 20_000_000
    async with await asyncio.start_server(stop_reading, "127.0.0.1", 0) as silent:
        port = silent.sockets[0].getsockname()[1]
        broadcast = Broadcast(f"redis://127.0.0.1:{port}")
        await broadcast.connect()
        publishing = asyncio.create_task(broadcast.publish("chatroom", message))
        await asyncio.sleep(0.1)
        if ends_with == "timeout":
            with pytest.raises(RedisTimeoutError):
                await within(publishing)
        await within(broadcast.disconnect(), 2)
        if ends_with == "disconnect":
            with pytest.raises(BroadcastDisconnected):
                await within(publishing)
        read_again.set()
        # An open socket would go on sending.
        assert await within(arrived) < len(message)


async def test_next_published_waits_for_the_first_subscribe(server: RedisServer) -> None:
    backend = redis_backend.RedisBackend(server.url)
    await backend.connect()
    try:
        waiting = asyncio.create_task(backend.next_published())
        await asyncio.sleep(0.2)
        assert not waiting.done()
        assert server.client_count("pubsub") == 0

        await backend.subscribe("chatroom")
        await backend.publish("chatroom", "hello")
        assert await within(waiting) == Event("chatroom", "hello")
    finally:
        await backend.disconnect()


async def test_backend_connects_again_after_a_loss(server: RedisServer) -> None:
    backend = redis_backend.RedisBackend(server.url)
    for message in ("first", "second"):
        await backend.connect()
        await backend.subscribe("chatroom")
        await backend.publish("chatroom", message)
        event = await within(backend.next_published())
        assert event == Event("chatroom", message)
        server.cli("CLIENT", "KILL", "TYPE", "pubsub")
        assert await within(backend.next_published()) is None
        await backend.disconnect()


async def test_client_list_names_this_library(server: RedisServer) -> None:
    name = f"lib-name=redis-py(permit-broadcaster_v{metadata.version('permit-broadcaster')})"
    async with Broadcast(server.url) as broadcast, broadcast.subscribe("chatroom"):
        for kind in ("normal", "pubsub"):
            clients = server.cli("CLIENT", "LIST", "TYPE", kind).splitlines()
            assert len([client for client in clients if name in client.split()]) == 1


@pytest.mark.parametrize("denied", ["-client|setinfo", "-client"])
async def test_user_that_may_not_set_client_info(server: RedisServer, denied: str) -> None:
    server.cli("ACL", "SETUSER", "app", "on", ">pw", "&*", "+@all", denied)
    server.cli("ACL", "LOG", "RESET")
    try:
        await _assert_works(f"redis://app:pw@localhost:{server.port}")
        assert "client|setinfo" in server.cli("ACL", "LOG")
    finally:
        server.cli("ACL", "DELUSER", "app")


async def test_server_without_the_client_command() -> None:
    with run_redis("--rename-command", "CLIENT", "") as server:
        await _assert_works(server.url)


def test_driver_info_without_a_usable_version(monkeypatch: pytest.MonkeyPatch) -> None:
    def not_installed(name: str) -> str:
        raise metadata.PackageNotFoundError(name)

    # A Redis client name takes neither spaces nor parentheses.
    for version in (not_installed, lambda _: "0.3.0 (patched)"):
        monkeypatch.setattr(metadata, "version", version)
        name = redis_backend.driver_info().formatted_name
        assert name == "redis-py(permit-broadcaster_vunknown)"


async def test_connections_have_tcp_keepalive(server: RedisServer) -> None:
    applied: list[tuple[object, ...]] = []
    original = socket.socket.setsockopt

    class RecordingSocket(socket.socket):
        @override
        def setsockopt(self, *args: Any) -> None:
            applied.append(args)
            original(self, *args)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket, "socket", RecordingSocket)
        async with Broadcast(server.url) as broadcast:
            applied.clear()
            async with broadcast.subscribe("chatroom"):
                pass
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in applied
    expected = tcp_keepalive_options(idle=30, interval=10, count=3)
    assert expected
    for option, value in expected.items():
        assert (socket.IPPROTO_TCP, option, value) in applied


def test_tcp_keepalive_options_are_accepted_by_a_socket() -> None:
    options = tcp_keepalive_options(idle=30, interval=10, count=3)
    assert sorted(options.values()) == [3, 10, 30]
    with socket.socket() as sock:
        for option, value in options.items():
            sock.setsockopt(socket.IPPROTO_TCP, option, value)
            assert sock.getsockopt(socket.IPPROTO_TCP, option) == value
