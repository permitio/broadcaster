import asyncio
import contextlib
import logging
import re
from collections import deque
from collections.abc import AsyncGenerator, Callable, Sequence
from importlib import metadata
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from redis import DriverInfo
from redis.asyncio import Connection, SSLConnection
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError, ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from broadcaster._backends._keepalive import tcp_keepalive_options
from broadcaster._backends.base import BroadcastBackend, override
from broadcaster._base import Event

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 10.0
SUBSCRIBE_TIMEOUT_SECONDS = 10.0
PUBLISH_TIMEOUT_SECONDS = 10.0
# The limit for a whole publish(), which may wait for its turn behind others.
PUBLISH_TOTAL_SECONDS = 60.0
PING_INTERVAL_SECONDS = 15.0
PING_TIMEOUT_SECONDS = 10.0
CLOSE_TIMEOUT_SECONDS = 1.0
# Sending waits while Redis has this many messages to answer. A batch may go over it.
MAX_UNANSWERED_MESSAGES = 1000
# Publishes that wait at the same time go out in one write, until it has this many bytes.
WRITE_BYTES = 65536

KEEPALIVE_IDLE_SECONDS = 30
KEEPALIVE_INTERVAL_SECONDS = 10
KEEPALIVE_PROBES = 3

TLS_OPTIONS = (
    "ssl_ca_certs",
    "ssl_cert_reqs",
    "ssl_certfile",
    "ssl_check_hostname",
    "ssl_keyfile",
)
CERT_REQS = ("none", "optional", "required")
BOOLEANS = {"true": True, "yes": True, "1": True, "false": False, "no": False, "0": False}


def driver_info() -> DriverInfo:
    """Return the names and versions that Redis shows for a connection in CLIENT LIST."""
    name = "permit-broadcaster"
    try:
        return DriverInfo().add_upstream_driver(name, metadata.version(name))
    except (metadata.PackageNotFoundError, ValueError):
        # Not installed as a package, or a version that Redis does not take in a name.
        return DriverInfo().add_upstream_driver(name, "unknown")


DRIVER_INFO = driver_info()


def connection_options(url: str) -> dict[str, Any]:
    """Return the redis-py connection options for a ``redis://`` or ``rediss://`` URL.

    The user name and the password are percent-decoded.

    Raises:
        ValueError: A part of the URL cannot be honoured. The message never holds the
            password, nor text that is part of one when a character in it splits the URL.
    """
    parts = urlsplit(url)
    if "@" in parts.path + parts.query + parts.fragment:
        raise ValueError(
            "The Redis URL has an '@' after its host. Percent-encode the characters '/', '?', "
            "'#' and '@' in the user name, the password and the options"
        )
    if parts.fragment:
        raise ValueError("The Redis URL has a fragment ('#'), which means nothing to Redis")
    port: int | None = 0
    with contextlib.suppress(ValueError):
        port = parts.port
    if port == 0:
        # Raised here, so that the error stands alone.
        raise ValueError("The port in the Redis URL is not a number from 1 to 65535")
    if not re.fullmatch(r"/?|/[0-9]+", parts.path):
        raise ValueError("The path of the Redis URL is not a database number, such as /1")
    options: dict[str, Any] = {
        "host": parts.hostname or "localhost",
        "port": port or 6379,
        "username": _decoded(parts.username),
        "password": _decoded(parts.password),
        "db": int(parts.path[1:] or 0),
    }
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    for name, value in query.items():
        if name not in TLS_OPTIONS:
            accepted = ", ".join(TLS_OPTIONS)
            raise ValueError(f"The Redis URL option {name!r} is not one of: {accepted}")
        if not value:
            raise ValueError(f"The Redis URL option {name!r} has no value")
    if parts.scheme == "rediss":
        options.update(_tls_options(query))
    elif query:
        raise ValueError("The Redis URL has TLS options, which need the rediss:// scheme")
    return options


def _decoded(credential: str | None) -> str | None:
    with contextlib.suppress(UnicodeDecodeError):
        return unquote(credential or "", errors="strict") or None
    # Raised here, so that the error stands alone.
    raise ValueError(
        "The user name or the password in the Redis URL is not UTF-8 text once percent-decoded"
    )


def _tls_options(query: dict[str, str]) -> dict[str, Any]:
    cert_reqs = query.get("ssl_cert_reqs", "required")
    if cert_reqs not in CERT_REQS:
        raise ValueError(f"ssl_cert_reqs in the Redis URL is not one of: {', '.join(CERT_REQS)}")
    check_hostname = BOOLEANS.get(query.get("ssl_check_hostname", str(cert_reqs != "none")).lower())
    if check_hostname is None:
        raise ValueError("ssl_check_hostname in the Redis URL is neither true nor false")
    if check_hostname and cert_reqs == "none":
        raise ValueError(
            "ssl_check_hostname=true in the Redis URL needs a certificate that is verified, "
            "and ssl_cert_reqs=none turns that off"
        )
    if "ssl_keyfile" in query and "ssl_certfile" not in query:
        raise ValueError("ssl_keyfile in the Redis URL needs ssl_certfile")
    options: dict[str, Any] = {
        **query,
        "ssl_cert_reqs": cert_reqs,
        "ssl_check_hostname": check_hostname,
    }
    try:
        SSLConnection(**options).ssl_context.get()
    except (OSError, ValueError) as error:
        # The error does not say which file.
        names = ("ssl_ca_certs", "ssl_certfile", "ssl_keyfile")
        files = ", ".join(f"{name}={query[name]}" for name in names if name in query)
        raise ValueError(
            f"A TLS file of the Redis URL cannot be used ({files}): {error}"
        ) from error
    return options


class _Connection(Connection):
    @override
    async def disconnect(self, *args: Any, **kwargs: Any) -> None:
        # Private in redis-py, which forgets it while closing. Another version may not have it.
        writer: Any = getattr(self, "_writer", None)
        try:
            await super().disconnect(*args, **kwargs)
        finally:
            # A socket stays open until a silent peer has read what was sent to it, or has
            # answered the TLS goodbye. This closes it now, and does nothing to a closed one.
            if writer is not None:
                writer.transport.abort()


class _TLSConnection(_Connection, SSLConnection):
    pass


class RedisBackend(BroadcastBackend):
    """Redis PUB/SUB, on one connection that publishes and one that subscribes.

    ``connect`` opens the publishing connection, and the first ``subscribe`` the subscriber
    connection. When the subscriber connection is lost, ``next_published`` returns None:
    nothing subscribes again by itself, because messages were missed meanwhile and the
    application has to know.
    """

    def __init__(self, url: str) -> None:
        self._options = connection_options(url)
        self._connection_class = _TLSConnection if urlsplit(url).scheme == "rediss" else _Connection
        self._publisher: _Publisher | None = None
        self._subscriber: _Subscriber | None = None

    @override
    async def connect(self) -> None:
        publisher = _Publisher(self._new_connection)
        await publisher.connect()
        self._publisher = publisher
        self._subscriber = _Subscriber(self._new_connection)

    @override
    async def disconnect(self) -> None:
        publisher, self._publisher = self._publisher, None
        subscriber, self._subscriber = self._subscriber, None
        try:
            if subscriber is not None:
                await subscriber.close()
        finally:
            if publisher is not None:
                await publisher.close()

    @override
    async def subscribe(self, channel: str) -> None:
        """Subscribe to ``channel`` and return once Redis has confirmed it."""
        if self._subscriber is None:
            raise RuntimeError("The Redis backend is not connected")
        await self._subscriber.subscribe(channel)

    @override
    async def unsubscribe(self, channel: str) -> None:
        if self._subscriber is not None:
            await self._subscriber.unsubscribe(channel)

    @override
    async def publish(self, channel: str, message: str) -> None:
        """Publish ``message``, on a new connection when the open one turns out to be dead."""
        if self._publisher is None:
            raise RuntimeError("The Redis backend is not connected")
        await self._publisher.publish(channel, [message])

    @override
    async def publish_some(self, channel: str, messages: Sequence[str]) -> int:
        """Publish ``messages`` in a pipeline, and count those answered before a failure."""
        if self._publisher is None:
            raise RuntimeError("The Redis backend is not connected")
        return await self._publisher.publish(channel, messages)

    @override
    async def next_published(self) -> Event | None:
        """Return the next event, or None once the subscriber connection is lost."""
        if self._subscriber is None:
            raise RuntimeError("The Redis backend is not connected")
        return await self._subscriber.next_event()

    def _new_connection(self) -> Connection:
        # A bare redis-py connection never retries, and unlike redis-py's PubSub it does not
        # subscribe again behind our back.
        return self._connection_class(
            **self._options,
            # RESP3 hands messages over as push data, outside of the replies.
            protocol=2,
            driver_info=DRIVER_INFO,
            socket_connect_timeout=CONNECT_TIMEOUT_SECONDS,
            socket_timeout=CONNECT_TIMEOUT_SECONDS,
            socket_keepalive=True,
            socket_keepalive_options=tcp_keepalive_options(
                KEEPALIVE_IDLE_SECONDS, KEEPALIVE_INTERVAL_SECONDS, KEEPALIVE_PROBES
            ),
        )


class _Publish:
    """The messages of one call, and what Redis has answered to them."""

    def __init__(self, channel: str, messages: Sequence[str]) -> None:
        self.channel = channel
        self.messages = messages
        # How many messages Redis took. The caller cancels it when it is cancelled itself.
        self.result = asyncio.Future[int]()
        self.sent_at: float | None = None
        self.sent_again = False
        self.unanswered = len(messages)
        self._taken = 0
        self._refusal: ResponseError | None = None

    def answer(self, refusal: ResponseError | None) -> None:
        self.unanswered -= 1
        self._refusal = self._refusal or refusal
        if self._refusal is None:
            self._taken += 1
        if not self.unanswered:
            self.finish(self._refusal)

    def finish(self, error: Exception | None) -> None:
        """End the call with the number of messages up to the first failure, or its error."""
        if self.result.done():
            return
        error = self._refusal or error
        if self._taken or error is None:
            self.result.set_result(self._taken)
        else:
            self.result.set_exception(error)

    def expire(self) -> None:
        """End the call, and leave the connection to the others, which Redis still answers."""
        self.finish(RedisTimeoutError("Redis was busy with other messages for too long"))

    def send_again(self) -> bool:
        """Prepare for another connection, unless Redis answered or it is the second loss."""
        if self.sent_again or self.unanswered < len(self.messages):
            return False
        self.sent_again = True
        self.sent_at = None
        return True


class _Publisher:
    """The publishing connection, a task that sends, and one that reads the replies.

    Publishers do not wait for each other's replies. At one round trip per message, a burst
    would take long. One queue keeps the order, also for what goes out again on a new
    connection.
    """

    def __init__(self, new_connection: Callable[[], Connection]) -> None:
        self._new_connection = new_connection
        self._connection: Connection | None = None
        self._writer: asyncio.Task[None] | None = None
        self._reader: asyncio.Task[None] | None = None
        # The reader, and those that still close a lost connection.
        self._readers: set[asyncio.Task[None]] = set()
        self._queue: deque[_Publish] = deque()
        self._may_send = asyncio.Event()
        # Redis answers commands in order.
        self._unanswered: deque[_Publish] = deque()
        self._unanswered_messages = 0
        self._answered_at = 0.0
        self._silence_check: asyncio.TimerHandle | None = None
        self._closed = False

    async def connect(self) -> None:
        await self._open()
        self._writer = asyncio.create_task(self._write())

    async def publish(self, channel: str, messages: Sequence[str]) -> int:
        """Send messages, and return how many Redis took, or raise when it is none."""
        if self._closed:
            raise RedisConnectionError("The Redis publishing connection was closed")
        publish = _Publish(channel, messages)
        self._queue.append(publish)
        self._may_send.set()
        expiry = asyncio.get_running_loop().call_later(PUBLISH_TOTAL_SECONDS, publish.expire)
        try:
            return await publish.result
        finally:
            expiry.cancel()

    async def close(self) -> None:
        self._closed = True
        closed = RedisConnectionError("The Redis publishing connection was closed")
        self._fail(self._queue, closed)
        try:
            # What was sent may finish. Nothing else is sent.
            if waiting := [p.result for p in self._unanswered if not p.result.done()]:
                await asyncio.wait(waiting, timeout=CLOSE_TIMEOUT_SECONDS)
        finally:
            self._fail(self._unanswered, closed)
            if self._silence_check is not None:
                self._silence_check.cancel()
            tasks = self._readers | ({self._writer} if self._writer is not None else set())
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.wait(tasks)

    def _fail(self, publishes: deque[_Publish], error: Exception) -> None:
        while publishes:
            publishes.popleft().finish(error)

    async def _open(self) -> None:
        connection = self._new_connection()
        await _open(connection)
        if self._closed:
            # Before Python 3.12 asyncio can miss the cancellation by close().
            await _close(connection)
            raise RedisConnectionError("The Redis publishing connection was closed")
        self._connection = connection
        self._reader = asyncio.create_task(self._read(connection))
        self._readers.add(self._reader)
        self._reader.add_done_callback(self._readers.discard)

    async def _write(self) -> None:
        while not self._closed:
            await self._may_send.wait()
            self._may_send.clear()
            while self._queue and self._unanswered_messages < MAX_UNANSWERED_MESSAGES:
                if self._queue[0].result.done():
                    self._queue.popleft()
                elif self._connection is None:
                    try:
                        await self._open()
                    except Exception as error:  # noqa: BLE001 - goes to those who wait for it.
                        self._fail(self._queue, error)
                else:
                    await self._send(self._connection)

    async def _send(self, connection: Connection) -> None:
        sending, packed = self._take_from_queue(connection)
        if not sending:
            return
        try:
            async with _time_limit(PUBLISH_TIMEOUT_SECONDS, "complete a PUBLISH"):
                await connection.send_packed_command(packed)
        except Exception as error:  # noqa: BLE001 - whatever it is, the next publish has to work.
            if isinstance(error, RedisTimeoutError):
                for publish in sending:
                    publish.finish(error)
            self._give_up(connection, error)
            return
        now = asyncio.get_running_loop().time()
        for publish in sending:
            publish.sent_at = now
        if self._silence_check is None:
            self._check_silence()

    def _take_from_queue(self, connection: Connection) -> tuple[list[_Publish], list[bytes]]:
        """Move the first publishes to the unanswered ones, and return them and their bytes."""
        sending: list[_Publish] = []
        packed: list[bytes] = []
        size = 0
        while (
            self._queue
            and size < WRITE_BYTES
            and self._unanswered_messages < MAX_UNANSWERED_MESSAGES
        ):
            publish = self._queue.popleft()
            if publish.result.done():
                continue
            try:
                parts = [
                    part
                    for message in publish.messages
                    for part in connection.pack_command("PUBLISH", publish.channel, message)
                ]
            except Exception as error:  # noqa: BLE001 - goes to the caller, whose text is invalid.
                publish.finish(error)
                continue
            packed += parts
            size += sum(map(len, parts))
            sending.append(publish)
            self._unanswered.append(publish)
            self._unanswered_messages += publish.unanswered
        return sending, packed

    def _check_silence(self) -> None:
        """Give up a connection on which Redis answers nothing for the whole time limit.

        The time that a publish waits for its turn, or behind others that Redis answers, does
        not count.
        """
        self._silence_check = None
        if not self._unanswered or self._unanswered[0].sent_at is None:
            return
        loop = asyncio.get_running_loop()
        silent_since = max(self._answered_at, self._unanswered[0].sent_at)
        left = silent_since + PUBLISH_TIMEOUT_SECONDS - loop.time()
        if left > 0:
            self._silence_check = loop.call_later(left, self._check_silence)
            return
        error = RedisTimeoutError(
            f"Redis did not complete a PUBLISH within {PUBLISH_TIMEOUT_SECONDS:g} s"
        )
        self._fail(self._unanswered, error)
        self._fail(self._queue, error)
        if self._connection is not None:
            self._give_up(self._connection, error)

    def _give_up(self, connection: Connection, error: Exception) -> None:
        if self._connection is connection and self._reader is not None:
            self._reader.cancel()
            self._lose(error)

    def _lose(self, error: Exception) -> None:
        """Forget the connection. What it did not answer goes out again, once and first."""
        self._connection = None
        lost, self._unanswered = self._unanswered, deque()
        self._unanswered_messages = 0
        for publish in reversed(lost):
            if not self._closed and publish.send_again():
                self._queue.appendleft(publish)
            else:
                publish.finish(error)
        self._may_send.set()

    async def _read(self, connection: Connection) -> None:
        try:
            await self._receive(connection)
        except Exception as error:  # noqa: BLE001 - whatever ends the reader ends the connection.
            logger.debug("Lost the Redis publishing connection: %s", type(error).__name__)
            if self._connection is connection:
                self._lose(error)
        finally:
            if self._connection is connection:
                self._connection = None
                await _close(connection)
            else:
                await connection.disconnect(nowait=True)

    async def _receive(self, connection: Connection) -> None:
        while True:
            try:
                reply = await connection.read_response(
                    timeout=PUBLISH_TIMEOUT_SECONDS, disconnect_on_error=False
                )
            except ResponseError as refusal:
                self._answer(refusal)
                continue
            if reply is not None:
                self._answer(None)

    def _answer(self, refusal: ResponseError | None) -> None:
        self._answered_at = asyncio.get_running_loop().time()
        publish = self._unanswered[0]
        publish.answer(refusal)
        self._unanswered_messages -= 1
        if not publish.unanswered:
            self._unanswered.popleft()
        if self._queue:
            self._may_send.set()


class _Subscriber:
    """The subscriber connection, and the task that reads everything Redis sends on it."""

    def __init__(self, new_connection: Callable[[], Connection]) -> None:
        self._new_connection = new_connection
        self._opening = asyncio.Lock()
        self._connection: Connection | None = None
        self._reader: asyncio.Task[None] | None = None
        self._events: asyncio.Queue[Event | None] = asyncio.Queue()
        self._channels: set[str] = set()
        # Redis answers commands in order: who waits for each answer, or None.
        self._unanswered: deque[asyncio.Future[None] | None] = deque()
        self._ended = False

    async def next_event(self) -> Event | None:
        event = await self._events.get()
        if event is None:
            # The end stays the end for whoever asks again.
            self._events.put_nowait(None)
        return event

    async def subscribe(self, channel: str) -> None:
        connection = await self._connected()
        confirmed = asyncio.Future[None]()
        # When sending fails nobody awaits the future, and asyncio would log its error.
        confirmed.add_done_callback(lambda done: done.cancelled() or done.exception())
        async with _time_limit(SUBSCRIBE_TIMEOUT_SECONDS, "confirm a SUBSCRIBE"):
            await self._send(connection, confirmed, "SUBSCRIBE", channel)
            await confirmed

    async def unsubscribe(self, channel: str) -> None:
        connection = self._connection
        if connection is None:
            return
        try:
            await self._send(connection, None, "UNSUBSCRIBE", channel)
        except RedisError:
            # The connection is lost, and the subscription with it. The reader reports it.
            logger.debug("Could not unsubscribe on a lost Redis connection")

    async def close(self) -> None:
        self._end()
        try:
            if self._reader is not None:
                self._reader.cancel()
                await asyncio.wait([self._reader])
        finally:
            connection = self._connection
            if connection is not None:
                self._forget(RedisConnectionError("The Redis subscriber connection was closed"))
                await _close(connection)

    def _end(self) -> None:
        self._ended = True
        self._events.put_nowait(None)

    async def _connected(self) -> Connection:
        async with self._opening:
            if self._connection is None and not self._ended:
                connection = self._new_connection()
                await _open(connection)
                self._connection = connection
                self._reader = asyncio.create_task(self._read(connection))
            if self._connection is None or self._ended:
                raise RedisConnectionError("The Redis subscriber connection has ended")
            return self._connection

    async def _send(
        self, connection: Connection, answered: asyncio.Future[None] | None, *command: str
    ) -> None:
        # Sending on a closed redis-py connection would open it again, without subscriptions.
        if not connection.is_connected:
            raise RedisConnectionError("The Redis subscriber connection is lost")
        # First, because a command that cannot be encoded gets no answer.
        packed = connection.pack_command(*command)
        self._unanswered.append(answered)
        await connection.send_packed_command(packed)

    async def _read(self, connection: Connection) -> None:
        try:
            await self._receive(connection)
        except Exception as error:  # noqa: BLE001 - whatever ends the reader ends the subscribers.
            if self._channels:
                logger.warning(
                    "Lost the Redis subscriber connection (%s): ending its subscribers",
                    type(error).__name__,
                )
                self._end()
            self._forget(error)
            await connection.disconnect(nowait=True)

    def _forget(self, error: Exception) -> None:
        self._connection = None
        for answered in self._unanswered:
            if answered is not None and not answered.done():
                answered.set_exception(error)
        self._unanswered.clear()

    async def _receive(self, connection: Connection) -> None:
        anything_arrived = _watch_arrivals(connection)
        pinged = False
        while True:
            timeout = PING_TIMEOUT_SECONDS if pinged else PING_INTERVAL_SECONDS
            try:
                # close() cancels this read. It then closes the connection and waits for the end.
                reply = await connection.read_response(
                    disable_decoding=True, timeout=timeout, disconnect_on_error=False
                )
            except ResponseError as refusal:
                answered = self._unanswered.popleft()
                if answered is not None and not answered.done():
                    answered.set_exception(refusal)
                pinged = False
                continue
            if reply is not None:
                self._handle(reply)
                pinged = False
            elif not pinged:
                anything_arrived()
                await self._send(connection, None, "PING")
                pinged = True
            elif not anything_arrived():
                raise RedisTimeoutError(f"Redis did not answer PING within {timeout:g} s")

    def _handle(self, reply: list[bytes] | bytes) -> None:
        kind, *details = reply if isinstance(reply, list) else [reply]
        if kind == b"message":
            try:
                event = Event(channel=details[0].decode(), message=details[1].decode())
            except UnicodeDecodeError:
                logger.warning("Skipped a Redis message that is not UTF-8 text")
                return
            self._events.put_nowait(event)
            return
        if kind == b"subscribe":
            self._channels.add(details[0].decode())
        elif kind == b"unsubscribe":
            self._channels.discard(details[0].decode())
        answered = self._unanswered.popleft()
        if answered is not None and not answered.done():
            answered.set_result(None)


def _watch_arrivals(connection: Connection) -> Callable[[], bool]:
    """Return a function that tells whether any bytes arrived since it was last called.

    The answer to a PING comes after the messages before it, and one of them can take long on
    a slow link. Its time also runs out when other code blocks the event loop. redis-py only
    tells of complete replies. The function always says no when it cannot see the bytes.
    """
    arrived = False

    def anything_arrived() -> bool:
        nonlocal arrived
        answer, arrived = arrived, False
        return answer

    try:
        # Private in redis-py, so another version may not have it.
        stream: Any = connection._reader  # noqa: SLF001
        feed_data = stream.feed_data

        def watched_feed_data(data: bytes) -> None:
            nonlocal arrived
            arrived = True
            feed_data(data)

        stream.feed_data = watched_feed_data
    except AttributeError:
        logger.debug("Cannot see a large message arrive with this version of redis-py")
    return anything_arrived


async def _open(connection: Connection) -> None:
    try:
        async with _time_limit(CONNECT_TIMEOUT_SECONDS, "accept a connection"):
            await connection.connect()
    except BaseException:
        await connection.disconnect(nowait=True)
        raise


async def _close(connection: Connection) -> None:
    try:
        # Without a limit it waits for a peer that no longer reads what was sent.
        async with asyncio.timeout(CLOSE_TIMEOUT_SECONDS):
            await connection.disconnect()
    except (RedisError, OSError) as error:
        logger.debug("Closing a Redis connection failed: %s", type(error).__name__)


@contextlib.asynccontextmanager
async def _time_limit(seconds: float, action: str) -> AsyncGenerator[None]:
    try:
        async with asyncio.timeout(seconds):
            yield
    except TimeoutError:
        raise RedisTimeoutError(f"Redis did not {action} within {seconds:g} s") from None
