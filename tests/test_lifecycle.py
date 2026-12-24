"""How a Broadcast starts, ends and cleans up, on a backend the tests control."""

import asyncio
import gc
import logging
from collections.abc import Awaitable, Callable, Coroutine

import pytest

from broadcaster import Broadcast, BroadcastDisconnected, Event, Unsubscribed
from broadcaster._backends.base import BroadcastBackend, override
from broadcaster._base import Subscriber
from tests.helpers import within

ERROR_TEXT = "text-from-the-server"


class FakeBackend(BroadcastBackend):
    """Delivers what the test feeds it, and records what the Broadcast asks of it."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.subscribed: set[str] = set()
        self.connections = 0
        self.published: list[tuple[str, str]] = []
        self.connect_error: Exception | None = None
        self.disconnect_error: Exception | None = None
        self.subscribe_error: Exception | None = None
        self.unsubscribe_error: Exception | None = None
        # What the calls of the backend wait for, and what one of them alone waits for.
        self.gate: asyncio.Event | None = None
        self.subscribe_gate: asyncio.Event | None = None
        self.unsubscribe_gate: asyncio.Event | None = None

    async def _pass_gate(self) -> None:
        await asyncio.sleep(0)
        if self.gate is not None:
            await self.gate.wait()

    @override
    async def connect(self) -> None:
        self.feed: asyncio.Queue[Event | Exception | None] = asyncio.Queue()
        self.connections += 1
        self.calls.append("connect")
        await self._pass_gate()
        if self.connect_error is not None:
            raise self.connect_error

    @override
    async def disconnect(self) -> None:
        self.calls.append("disconnect")
        await self._pass_gate()
        self.connections = 0
        self.subscribed.clear()
        if self.disconnect_error is not None:
            raise self.disconnect_error

    @override
    async def subscribe(self, channel: str) -> None:
        self.calls.append(f"subscribe {channel}")
        # A broker acts on a subscribe before the caller hears of it.
        self.subscribed.add(channel)
        await self._pass_gate()
        if self.subscribe_gate is not None:
            await self.subscribe_gate.wait()
        if self.subscribe_error is not None:
            raise self.subscribe_error

    @override
    async def unsubscribe(self, channel: str) -> None:
        self.calls.append(f"unsubscribe {channel}")
        await self._pass_gate()
        if self.unsubscribe_gate is not None:
            await self.unsubscribe_gate.wait()
        if self.unsubscribe_error is not None:
            raise self.unsubscribe_error
        self.subscribed.discard(channel)

    @override
    async def publish(self, channel: str, message: str) -> None:
        self.published.append((channel, message))
        if channel in self.subscribed:
            await self.feed.put(Event(channel, message))

    @override
    async def next_published(self) -> Event | None:
        item = await self.feed.get()
        if isinstance(item, Exception):
            raise item
        return item


def make_broadcast() -> tuple[Broadcast, FakeBackend]:
    broadcast = Broadcast("memory://")
    backend = broadcast._backend = FakeBackend()
    return broadcast, backend


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


# --- the listener ends ---------------------------------------------------------


async def test_backend_error_ends_every_subscriber_with_that_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    broadcast, backend = make_broadcast()
    error = OSError(ERROR_TEXT)
    async with (
        broadcast,
        broadcast.subscribe("a") as one,
        broadcast.subscribe("a") as two,
        broadcast.subscribe("b") as three,
    ):
        await backend.feed.put(error)
        for subscriber in (one, two, three):
            with pytest.raises(BroadcastDisconnected) as raised:
                await within(subscriber.get())
            assert raised.value.__cause__ is error

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "OSError" in errors[0].getMessage()
    assert ERROR_TEXT not in caplog.text


async def test_backend_error_is_raised_by_iteration_after_the_events_before_it() -> None:
    broadcast, backend = make_broadcast()
    received: list[str] = []

    async def read(subscriber: Subscriber) -> None:
        async for event in subscriber:
            received.append(event.message)  # noqa: PERF401 - what came before the error counts.

    async with broadcast, broadcast.subscribe("a") as subscriber:
        await broadcast.publish("a", "1")
        await broadcast.publish("a", "2")
        await backend.feed.put(OSError())
        with pytest.raises(BroadcastDisconnected):
            await within(read(subscriber))
    assert received == ["1", "2"]


async def test_lost_connection_ends_iteration_quietly() -> None:
    broadcast, backend = make_broadcast()
    async with broadcast, broadcast.subscribe("a") as subscriber:
        await broadcast.publish("a", "1")
        await backend.feed.put(None)

        async def read() -> list[str]:
            return [event.message async for event in subscriber]

        assert await within(read()) == ["1"]


@pytest.mark.parametrize(
    ("end", "expected"), [(None, Unsubscribed), (OSError(), BroadcastDisconnected)]
)
async def test_an_ended_subscriber_stays_ended(
    end: Exception | None, expected: type[Exception]
) -> None:
    broadcast, backend = make_broadcast()
    async with broadcast, broadcast.subscribe("a") as subscriber:
        readers = [asyncio.create_task(subscriber.get()) for _ in range(2)]
        await settle()
        await backend.feed.put(end)
        results = await within(asyncio.gather(*readers, return_exceptions=True))
        assert [type(result) for result in results] == [expected, expected]
        with pytest.raises(expected):
            await within(subscriber.get())


async def test_a_subscriber_that_ended_with_an_error_keeps_it_after_its_block() -> None:
    broadcast, backend = make_broadcast()
    async with broadcast:
        async with broadcast.subscribe("a") as subscriber:
            await backend.feed.put(OSError())
            await settle()
        for _ in range(3):
            with pytest.raises(BroadcastDisconnected):
                await within(subscriber.get())


@pytest.mark.parametrize("end", [None, OSError()])
async def test_subscribe_and_publish_fail_once_the_listener_ended(end: Exception | None) -> None:
    broadcast, backend = make_broadcast()
    async with broadcast, broadcast.subscribe("a"):
        await backend.feed.put(end)
        await settle()
        with pytest.raises(BroadcastDisconnected) as raised:
            await broadcast.publish("a", "lost")
        assert raised.value.__cause__ is end
        with pytest.raises(BroadcastDisconnected) as raised:
            async with broadcast.subscribe("b"):
                pass
        assert raised.value.__cause__ is end
    assert backend.published == []
    assert "subscribe b" not in backend.calls


@pytest.mark.parametrize("end", [None, OSError()])
async def test_publish_only_broadcast_outlives_its_listener(end: Exception | None) -> None:
    broadcast, backend = make_broadcast()
    async with broadcast:
        await backend.feed.put(end)
        await settle()
        await broadcast.publish("a", "still works")
        with pytest.raises(BroadcastDisconnected):
            async with broadcast.subscribe("a"):
                pass
        await broadcast.publish("a", "and again")
    assert backend.published == [("a", "still works"), ("a", "and again")]


def test_disconnected_is_a_connection_error() -> None:
    assert issubclass(BroadcastDisconnected, ConnectionError)


async def test_listener_ending_while_a_subscribe_is_in_flight() -> None:
    broadcast, backend = make_broadcast()

    async def subscribe() -> None:
        async with broadcast.subscribe("a") as subscriber:
            await subscriber.get()

    async with broadcast:
        backend.gate = asyncio.Event()
        task = asyncio.create_task(subscribe())
        await settle()
        await backend.feed.put(OSError())
        await settle()
        backend.gate.set()
        with pytest.raises(BroadcastDisconnected):
            await within(task)


# --- disconnect ------------------------------------------------------------------


async def test_disconnect_after_a_listener_error_releases_the_backend() -> None:
    broadcast, backend = make_broadcast()
    await broadcast.connect()
    await backend.feed.put(OSError())
    await settle()
    await broadcast.disconnect()
    assert backend.connections == 0


async def test_disconnect_ends_waiting_subscribers() -> None:
    broadcast, backend = make_broadcast()
    await broadcast.connect()

    async def read() -> list[Event]:
        async with broadcast.subscribe("a") as subscriber:
            return [event async for event in subscriber]

    task = asyncio.create_task(read())
    await settle()
    await broadcast.disconnect()
    assert await within(task) == []
    assert backend.connections == 0


@pytest.mark.parametrize("listener_error", [None, OSError()])
@pytest.mark.parametrize("disconnect_error", [None, RuntimeError()])
async def test_leaving_the_context_keeps_the_callers_exception(
    listener_error: Exception | None, disconnect_error: Exception | None
) -> None:
    broadcast, backend = make_broadcast()
    backend.disconnect_error = disconnect_error
    with pytest.raises(KeyError):  # noqa: PT012 - the block is what is tested.
        async with broadcast:
            if listener_error is not None:
                await backend.feed.put(listener_error)
                await settle()
            raise KeyError("the caller's own")
    assert backend.connections == 0


async def test_disconnect_reports_a_backend_that_fails_to_disconnect() -> None:
    broadcast, backend = make_broadcast()
    backend.disconnect_error = RuntimeError("cannot release")
    with pytest.raises(RuntimeError, match="cannot release"):
        async with broadcast:
            pass


async def test_a_cancelled_disconnect_still_releases_the_backend() -> None:
    broadcast, backend = make_broadcast()
    await broadcast.connect()
    backend.gate = asyncio.Event()
    task = asyncio.create_task(broadcast.disconnect())
    await settle()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await within(task)
    backend.gate.set()
    await settle()
    assert backend.connections == 0


async def test_a_cancelled_disconnect_that_fails_later_is_logged_by_its_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broadcast, backend = make_broadcast()
    await broadcast.connect()
    backend.gate = asyncio.Event()
    backend.disconnect_error = RuntimeError(ERROR_TEXT)
    task = asyncio.create_task(broadcast.disconnect())
    await settle()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await within(task)
    backend.gate.set()
    await settle()
    del broadcast, task
    gc.collect()  # asyncio logs an error that nobody retrieved when its task goes away.
    assert [r.getMessage() for r in caplog.records] == [
        "A cancelled call left a failure: RuntimeError"
    ]


async def test_connect_waits_for_a_cancelled_disconnect_to_finish() -> None:
    broadcast, backend = make_broadcast()
    await broadcast.connect()
    backend.gate = asyncio.Event()
    leaving = asyncio.create_task(broadcast.disconnect())
    await settle()
    leaving.cancel()
    connecting = asyncio.create_task(broadcast.connect())
    await settle()
    backend.gate.set()
    await within(connecting)
    assert backend.calls == ["connect", "disconnect", "connect"]
    assert backend.connections == 1
    await broadcast.disconnect()


async def test_a_second_disconnect_waits_until_the_backend_is_released() -> None:
    broadcast, backend = make_broadcast()
    await broadcast.connect()
    backend.gate = asyncio.Event()
    first = asyncio.create_task(broadcast.disconnect())
    await settle()
    second = asyncio.create_task(broadcast.disconnect())
    await settle()
    assert not second.done()
    backend.gate.set()
    await within(second)
    assert backend.connections == 0
    await within(first)
    assert backend.calls == ["connect", "disconnect"]


async def test_disconnect_ends_a_connect_in_progress() -> None:
    broadcast, backend = make_broadcast()
    backend.gate = asyncio.Event()
    connecting = asyncio.create_task(broadcast.connect())
    await settle()
    disconnecting = asyncio.create_task(broadcast.disconnect())
    await settle()
    calls, waited = list(backend.calls), not disconnecting.done()
    backend.gate.set()
    await within(disconnecting)
    # The backend stopped connecting, and released what it opened before anyone went on.
    assert calls == ["connect", "disconnect"]
    assert waited
    assert backend.connections == 0
    with pytest.raises(BroadcastDisconnected, match="while it was connecting"):
        await within(connecting)

    async with broadcast:
        assert await exchange(broadcast) == "hi"


async def test_disconnect_ends_a_reconnect_that_still_releases_the_old_connection() -> None:
    broadcast, backend = make_broadcast()
    await broadcast.connect()
    await backend.feed.put(None)
    await settle()
    backend.gate = asyncio.Event()
    connecting = asyncio.create_task(broadcast.connect())
    await settle()
    disconnecting = asyncio.create_task(broadcast.disconnect())
    await settle()
    backend.gate.set()
    await within(disconnecting)
    with pytest.raises(BroadcastDisconnected, match="while it was connecting"):
        await within(connecting)
    assert backend.calls == ["connect", "disconnect"]


def test_a_disconnect_that_the_end_of_the_loop_cancels_releases_the_backend() -> None:
    broadcast, backend = make_broadcast()
    disconnecting: list[asyncio.Task[None]] = []

    async def run() -> None:
        await broadcast.connect()
        disconnecting.append(asyncio.create_task(broadcast.disconnect()))
        # One step for disconnect(), and one for the release to start waiting for the listener.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert backend.calls == ["connect"]

    asyncio.run(run())
    assert disconnecting[0].cancelled()
    assert backend.calls == ["connect", "disconnect"]
    assert backend.connections == 0


async def test_disconnect_without_a_connection_does_nothing() -> None:
    broadcast, backend = make_broadcast()
    await broadcast.disconnect()
    assert backend.calls == []
    await broadcast.connect()
    await broadcast.disconnect()
    await broadcast.disconnect()
    assert backend.calls == ["connect", "disconnect"]


# --- connect ---------------------------------------------------------------------


@pytest.mark.parametrize("disconnect_error", [None, RuntimeError()])
async def test_a_failed_connect_releases_what_it_opened(disconnect_error: Exception | None) -> None:
    broadcast, backend = make_broadcast()
    backend.connect_error = OSError("no route")
    backend.disconnect_error = disconnect_error
    with pytest.raises(OSError, match="no route"):
        await broadcast.connect()
    assert backend.connections == 0

    await broadcast.disconnect()
    backend.connect_error = backend.disconnect_error = None
    async with broadcast:
        await broadcast.publish("a", "works")
    assert backend.published == [("a", "works")]


async def test_a_cancelled_connect_releases_what_it_opened() -> None:
    broadcast, backend = make_broadcast()
    backend.gate = asyncio.Event()
    task = asyncio.create_task(broadcast.connect())
    await settle()
    task.cancel()
    await settle()
    backend.gate.set()
    with pytest.raises(asyncio.CancelledError):
        await within(task)
    assert backend.connections == 0


async def test_connecting_twice_opens_one_connection() -> None:
    broadcast, backend = make_broadcast()
    await asyncio.gather(broadcast.connect(), broadcast.connect())
    await broadcast.connect()
    assert backend.calls == ["connect"]
    async with broadcast.subscribe("a") as subscriber:
        await broadcast.publish("a", "once")
        assert (await within(subscriber.get())).message == "once"
    await broadcast.disconnect()
    assert backend.connections == 0


@pytest.mark.parametrize("end", [None, OSError()])
async def test_connect_reconnects_once_the_listener_ended(end: Exception | None) -> None:
    broadcast, backend = make_broadcast()
    await broadcast.connect()
    async with broadcast.subscribe("a"):
        await backend.feed.put(end)
        await settle()
        await broadcast.connect()
        assert backend.calls == ["connect", "subscribe a", "disconnect", "connect"]
        async with broadcast.subscribe("a") as subscriber:
            await broadcast.publish("a", "back")
            assert (await within(subscriber.get())).message == "back"
    assert backend.calls.count("unsubscribe a") == 1
    await broadcast.disconnect()


async def test_using_a_broadcast_that_is_not_connected() -> None:
    broadcast, _ = make_broadcast()
    with pytest.raises(BroadcastDisconnected, match="call connect"):
        await broadcast.publish("a", "1")
    with pytest.raises(BroadcastDisconnected, match="call connect"):
        async with broadcast.subscribe("a"):
            pass


# --- subscribe and unsubscribe -----------------------------------------------------


@pytest.mark.parametrize("unsubscribe_error", [None, RuntimeError()])
async def test_an_exception_in_the_body_unsubscribes(unsubscribe_error: Exception | None) -> None:
    broadcast, backend = make_broadcast()
    backend.unsubscribe_error = unsubscribe_error
    async with broadcast:
        with pytest.raises(KeyError):
            async with broadcast.subscribe("a"):
                raise KeyError("the caller's own")
        assert backend.calls == ["connect", "subscribe a", "unsubscribe a"]
        backend.unsubscribe_error = None
        async with broadcast.subscribe("a") as subscriber:
            await broadcast.publish("a", "clean")
            assert (await within(subscriber.get())).message == "clean"
        assert backend.subscribed == set()


async def test_unsubscribe_error_is_raised_when_the_body_succeeded() -> None:
    broadcast, backend = make_broadcast()
    backend.unsubscribe_error = RuntimeError("refused")
    async with broadcast:
        with pytest.raises(RuntimeError, match="refused"):
            async with broadcast.subscribe("a"):
                pass


async def test_a_cancelled_subscriber_unsubscribes() -> None:
    broadcast, backend = make_broadcast()

    async def read() -> None:
        async with broadcast.subscribe("a") as subscriber:
            await subscriber.get()

    async with broadcast:
        task = asyncio.create_task(read())
        await settle()
        assert backend.subscribed == {"a"}
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await within(task)
        assert backend.subscribed == set()


async def test_concurrent_subscribes_to_one_channel_both_receive() -> None:
    broadcast, backend = make_broadcast()
    ready = []

    async def read() -> str:
        async with broadcast.subscribe("a") as subscriber:
            ready.append(True)
            return (await subscriber.get()).message

    async with broadcast:
        tasks = [asyncio.create_task(read()) for _ in range(3)]
        await settle()
        assert len(ready) == 3
        await broadcast.publish("a", "all")
        assert await within(asyncio.gather(*tasks)) == ["all"] * 3
        assert backend.calls == ["connect", "subscribe a", "unsubscribe a"]


async def test_subscribe_while_the_last_subscriber_is_leaving() -> None:
    broadcast, backend = make_broadcast()

    async def read() -> str:
        async with broadcast.subscribe("a") as subscriber:
            return (await subscriber.get()).message

    async with broadcast:
        async with broadcast.subscribe("a"):
            backend.unsubscribe_gate = asyncio.Event()
            asyncio.get_running_loop().call_later(0.05, backend.unsubscribe_gate.set)
            task = asyncio.create_task(settle_then(read))
        await settle()
        assert backend.subscribed == {"a"}
        await broadcast.publish("a", "not deaf")
        assert await within(task) == "not deaf"


async def settle_then(function: Callable[[], Awaitable[str]]) -> str:
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    return await function()


async def test_sharing_a_channel_does_not_wait_for_another_channel() -> None:
    broadcast, backend = make_broadcast()

    async def visit(channel: str) -> None:
        async with broadcast.subscribe(channel):
            pass

    async with broadcast, broadcast.subscribe("a"):
        backend.subscribe_gate = asyncio.Event()
        slow = asyncio.create_task(visit("slow"))
        await settle()
        asyncio.get_running_loop().call_later(0.5, backend.subscribe_gate.set)
        await visit("a")
        assert not slow.done()
        await within(slow)
        assert backend.subscribed == {"a"}


async def test_one_of_two_subscribers_leaving_keeps_the_channel() -> None:
    broadcast, backend = make_broadcast()
    async with broadcast:
        async with broadcast.subscribe("a") as staying:
            async with broadcast.subscribe("a"):
                pass
            await broadcast.publish("a", "still here")
            assert (await within(staying.get())).message == "still here"
        assert backend.subscribed == set()


async def test_an_event_that_arrives_before_subscribe_returns_is_kept() -> None:
    broadcast, backend = make_broadcast()

    async def read() -> str:
        async with broadcast.subscribe("a") as subscriber:
            return (await subscriber.get()).message

    async with broadcast:
        backend.gate = asyncio.Event()
        task = asyncio.create_task(read())
        await settle()
        await backend.feed.put(Event("a", "early"))
        await settle()
        backend.gate.set()
        assert await within(task) == "early"


async def test_a_refused_subscribe_leaves_the_channel_free() -> None:
    broadcast, backend = make_broadcast()
    backend.subscribe_error = RuntimeError("refused")
    async with broadcast:
        with pytest.raises(RuntimeError, match="refused"):
            async with broadcast.subscribe("a"):
                pass
        backend.subscribe_error = None
        async with broadcast.subscribe("a") as subscriber:
            await broadcast.publish("a", "accepted")
            assert (await within(subscriber.get())).message == "accepted"


async def test_a_failed_subscribe_is_undone() -> None:
    broadcast, backend = make_broadcast()
    backend.subscribe_error = TimeoutError("not confirmed in time")
    async with broadcast:
        with pytest.raises(TimeoutError, match="not confirmed"):
            async with broadcast.subscribe("a"):
                pass
        assert backend.subscribed == set()


async def test_a_cancelled_subscribe_is_undone() -> None:
    broadcast, backend = make_broadcast()

    async def subscribe() -> None:
        async with broadcast.subscribe("a"):
            pass

    async with broadcast:
        backend.subscribe_gate = asyncio.Event()
        task = asyncio.create_task(subscribe())
        await settle()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await within(task)
        await settle()
        assert backend.subscribed == set()


@pytest.mark.parametrize("unsubscribe_error", [None, RuntimeError(ERROR_TEXT)])
async def test_a_subscriber_cancelled_while_it_leaves_still_unsubscribes(
    caplog: pytest.LogCaptureFixture, unsubscribe_error: Exception | None
) -> None:
    broadcast, backend = make_broadcast()

    async def visit() -> None:
        async with broadcast.subscribe("a"):
            pass

    async with broadcast, broadcast.subscribe("b"):
        backend.unsubscribe_gate = asyncio.Event()
        leaving = asyncio.create_task(visit())
        await settle()
        assert backend.calls[-1] == "unsubscribe a"
        leaving.cancel()
        await settle()
        assert leaving.cancelled()
        backend.unsubscribe_error = unsubscribe_error
        backend.unsubscribe_gate.set()
        await settle()
        backend.unsubscribe_error = None
        assert backend.subscribed == ({"b"} if unsubscribe_error is None else {"a", "b"})
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == (0 if unsubscribe_error is None else 1)
    assert ERROR_TEXT not in caplog.text


async def test_a_subscriber_cancelled_while_it_waits_to_leave_still_unsubscribes() -> None:
    broadcast, backend = make_broadcast()
    leave = asyncio.Event()

    async def visit(channel: str) -> None:
        async with broadcast.subscribe(channel):
            await leave.wait()

    async with broadcast:
        leaving = asyncio.create_task(visit("a"))
        await settle()
        backend.subscribe_gate = asyncio.Event()
        slow = asyncio.create_task(visit("slow"))
        await settle()
        leave.set()
        await settle()
        leaving.cancel()
        await settle()
        assert leaving.cancelled()
        backend.subscribe_gate.set()
        await within(slow)
        assert backend.subscribed == set()


# --- subscribe and unsubscribe while the broadcast disconnects ----------------------


async def test_disconnect_ends_a_subscribe_in_progress_first() -> None:
    broadcast, backend = make_broadcast()

    async def subscribe() -> None:
        async with broadcast.subscribe("a"):
            pass

    await broadcast.connect()
    backend.subscribe_gate = asyncio.Event()
    tasks = [asyncio.create_task(subscribe()) for _ in range(2)]
    await settle()
    await within(broadcast.disconnect())
    results = await within(asyncio.gather(*tasks, return_exceptions=True))
    assert [type(result) for result in results] == [BroadcastDisconnected] * 2
    assert "was disconnected" in str(results[0])
    assert backend.calls == ["connect", "subscribe a", "disconnect"]


async def test_disconnect_waits_for_a_subscribe_that_ends_slowly() -> None:
    class SlowToStop(FakeBackend):
        @override
        async def subscribe(self, channel: str) -> None:
            try:
                await super().subscribe(channel)
            finally:
                await asyncio.sleep(0.05)
                self.calls.append("stopped")

    async def subscribe() -> None:
        async with broadcast.subscribe("a"):
            pass

    broadcast = Broadcast("memory://")
    backend = broadcast._backend = SlowToStop()
    await broadcast.connect()
    backend.subscribe_gate = asyncio.Event()
    subscribing = asyncio.create_task(subscribe())
    await settle()
    await within(broadcast.disconnect())
    # The backend is not released while one of its calls still runs.
    assert backend.calls == ["connect", "subscribe a", "stopped", "disconnect"]
    with pytest.raises(BroadcastDisconnected):
        await within(subscribing)


async def test_disconnect_ends_an_unsubscribe_in_progress_first() -> None:
    broadcast, backend = make_broadcast()

    async def visit() -> None:
        async with broadcast.subscribe("a"):
            pass

    await broadcast.connect()
    backend.unsubscribe_gate = asyncio.Event()
    leaving = asyncio.create_task(visit())
    await settle()
    await within(broadcast.disconnect())
    await within(leaving)

    # What was left of the old connection must not touch the new one.
    await broadcast.connect()
    async with broadcast.subscribe("a") as subscriber:
        backend.unsubscribe_gate.set()
        await settle()
        await broadcast.publish("a", "not deaf")
        assert (await within(subscriber.get())).message == "not deaf"
    await broadcast.disconnect()


async def test_subclass_that_sets_its_own_backend() -> None:
    class Custom(Broadcast):
        def __init__(self) -> None:
            self._backend = FakeBackend()
            self._subscribers = {}

    async with Custom() as broadcast, broadcast.subscribe("a") as subscriber:
        await broadcast.publish("a", "custom")
        assert (await within(subscriber.get())).message == "custom"


async def test_broadcast_reused_across_event_loops() -> None:
    # The README creates the Broadcast at import, before any loop runs.
    broadcast, _ = make_broadcast()

    async def run() -> str:
        async with broadcast, broadcast.subscribe("a") as subscriber:
            await broadcast.publish("a", "hi")
            return (await subscriber.get()).message

    loop = asyncio.get_running_loop()
    for _ in range(2):
        assert await loop.run_in_executor(None, lambda: asyncio.run(run())) == "hi"


# --- event loops -------------------------------------------------------------------


async def exchange(broadcast: Broadcast) -> str:
    async with broadcast.subscribe("a") as subscriber:
        await broadcast.publish("a", "hi")
        return (await within(subscriber.get())).message


def test_concurrent_connects_in_one_event_loop_after_another() -> None:
    broadcast, backend = make_broadcast()

    async def run() -> str:
        await asyncio.gather(broadcast.connect(), broadcast.connect())
        try:
            return await exchange(broadcast)
        finally:
            await broadcast.disconnect()

    assert [asyncio.run(run()) for _ in range(2)] == ["hi", "hi"]
    assert backend.connections == 0


@pytest.mark.parametrize("cancel_tasks", [True, False])
def test_connect_replaces_a_connection_whose_event_loop_closed(*, cancel_tasks: bool) -> None:
    broadcast, backend = make_broadcast()
    if cancel_tasks:
        asyncio.run(broadcast.connect())
    else:
        loop = asyncio.new_event_loop()
        loop.run_until_complete(broadcast.connect())
        loop.close()

    async def run() -> str:
        with pytest.raises(BroadcastDisconnected):
            await broadcast.publish("a", "nobody is connected")
        await broadcast.connect()
        return await exchange(broadcast)

    assert asyncio.run(run()) == "hi"
    assert backend.calls[:3] == ["connect", "disconnect", "connect"]
    # asyncio logs the task that the closed loop left behind: here, not in a later test.
    gc.collect()


def test_connect_does_not_wait_for_a_disconnect_that_a_closed_loop_left_behind() -> None:
    broadcast, backend = make_broadcast()
    loop = asyncio.new_event_loop()
    loop.run_until_complete(broadcast.connect())
    backend.gate = asyncio.Event()
    disconnecting = loop.create_task(broadcast.disconnect())
    loop.run_until_complete(settle())
    assert not disconnecting.done()
    loop.close()
    backend.gate = None

    async def run() -> str:
        async with broadcast:
            return await exchange(broadcast)

    assert asyncio.run(run()) == "hi"
    del disconnecting
    # asyncio logs the tasks that the closed loop left behind: here, not in a later test.
    gc.collect()


@pytest.mark.parametrize("disconnect_error", [None, RuntimeError("Event loop is closed")])
def test_disconnect_releases_the_backend_of_a_closed_event_loop(
    disconnect_error: Exception | None, caplog: pytest.LogCaptureFixture
) -> None:
    broadcast, backend = make_broadcast()
    asyncio.run(broadcast.connect())
    backend.disconnect_error = disconnect_error
    asyncio.run(broadcast.disconnect())
    assert backend.calls == ["connect", "disconnect"]
    assert ("disconnect failed" in caplog.text) is (disconnect_error is not None)


async def test_a_second_running_event_loop_is_refused() -> None:
    broadcast, backend = make_broadcast()

    async def subscribe() -> None:
        async with broadcast.subscribe("a"):
            pass

    def in_another_loop(use: Callable[[], Coroutine[None, None, None]]) -> None:
        with pytest.raises(RuntimeError, match="another event loop"):
            asyncio.run(use())

    async with broadcast:
        for use in (
            broadcast.connect,
            broadcast.disconnect,
            subscribe,
            lambda: broadcast.publish("a", "1"),
        ):
            await asyncio.to_thread(in_another_loop, use)
        assert await exchange(broadcast) == "hi"
    assert backend.connections == 0
