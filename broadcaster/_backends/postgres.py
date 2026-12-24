import asyncio
import contextlib
import logging
import os
import re
import socket
from collections.abc import AsyncGenerator, Iterator, Sequence
from typing import ClassVar, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import asyncpg

from broadcaster._backends._keepalive import tcp_keepalive_options
from broadcaster._backends.base import BroadcastBackend, override
from broadcaster._base import Event

logger = logging.getLogger(__name__)

MAX_POOL_SIZE_VARIABLE = "BROADCASTER_PG_MAX_POOL_SIZE"
DEFAULT_MAX_POOL_SIZE = 10
# The longest name that pg_notify() accepts.
MAX_CHANNEL_BYTES = 63
# One for a Broadcast that listens, one ready for another that publishes.
MIN_POOL_SIZE = 2

# Seconds to wait for the server to run one command. asyncpg then asks it to cancel the
# command, waits as long again, and closes the connection if that goes unanswered too.
COMMAND_TIMEOUT = 10.0
# Seconds without a message before the backend asks the server for a sign of life.
QUIET_SECONDS_BEFORE_CHECK = 15.0
# Seconds to wait for a publish in progress, and then for the server, when a connection
# goes back to the pool.
RELEASE_TIMEOUT = 10.0

# What NOTIFY takes, in bytes.
MAX_MESSAGE_SIZE = 7999
# Messages in one transaction of publish_many(), so that COMMAND_TIMEOUT is enough for it.
MAX_TRANSACTION_MESSAGES = 1000

# TCP keepalive on the Postgres connections.
#
# A LISTEN connection is idle by nature: it sends nothing and waits for NOTIFYs.
# If the server's address goes silent without closing the socket (RDS Multi-AZ
# failover, network partition, node death) the client never receives a FIN/RST,
# the kernel keeps the socket ESTABLISHED forever, and the listener is deaf
# without any error. libpq clients get SO_KEEPALIVE for free (``keepalives=1``
# is the libpq default); asyncpg exposes no such option (MagicStack/asyncpg#606),
# so we set it on the socket ourselves, with the libpq parameter names so the
# knobs look familiar in the URL:
#
#   postgres://user:pw@host/db?keepalives=1&keepalives_idle=30&keepalives_interval=10&keepalives_count=3
#
# Defaults: on, 30 s idle, 10 s between probes, 3 lost probes -> the connection
# errors within ~60 s of the peer going silent and asyncpg's termination
# listener fires. ``keepalives=0`` disables it. The parameters are stripped from
# the URL before it reaches asyncpg (asyncpg would otherwise forward unknown
# query parameters to the server as session settings).
KEEPALIVE_PARAMS = (
    "keepalives",
    "keepalives_idle",
    "keepalives_interval",
    "keepalives_count",
)
DEFAULT_KEEPALIVE: dict[str, int] = {
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
}


HOST_AND_PORT = re.compile(r"(\[[^\]]*\]|[^:]*)(:[0-9]*)?")


def _check_authority(url: str) -> None:
    """Refuse a URL whose host or port is not valid."""
    parts = urlsplit(url)
    credentials, _, hosts = parts.netloc.rpartition("@")
    if (
        "@" in credentials
        or "@" in parts.fragment
        or not all(HOST_AND_PORT.fullmatch(host) for host in hosts.split(","))
    ):
        raise ValueError(
            "The host or port in the Postgres URL is not valid. Percent-encode the characters "
            "'/', '?', '#' and '@' in the user name and the password"
        )


def split_keepalive_options(url: str) -> tuple[str, dict[str, int]]:
    """Return ``(url_without_keepalive_params, keepalive_options)``.

    An absent parameter has its value from DEFAULT_KEEPALIVE. Other parameters stay
    in the URL. A value that is not an integer raises ValueError (a typo in the URL
    should not silently turn keepalive off).
    """
    parts = urlsplit(url)
    options = dict(DEFAULT_KEEPALIVE)
    remaining = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key in KEEPALIVE_PARAMS:
            try:
                options[key] = int(value)
            except ValueError:
                raise ValueError(
                    f"{key} in the Postgres URL must be a whole number, got {value!r}"
                ) from None
        else:
            remaining.append((key, value))
    clean_url = urlunsplit(parts._replace(query=urlencode(remaining)))
    return clean_url, options


def apply_tcp_keepalive(sock: socket.socket, idle: int, interval: int, count: int) -> bool:
    """Enable TCP keepalive on ``sock`` with the given timings (seconds).

    A timing of 0 or less leaves the kernel default. A platform without the timers
    still gets SO_KEEPALIVE. Returns True if SO_KEEPALIVE was set. Never raises: a
    socket that refuses an option is left as is and the failure is logged. A Unix
    socket has no peer that can go silent, so nothing is set on it.

    The kernel sends no keepalive probes while sent data is unacknowledged; it
    retransmits instead, for about 15 minutes on Linux. TCP_USER_TIMEOUT (Linux)
    bounds that to the time keepalive takes.
    """
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        return False
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except (OSError, AttributeError) as exc:
        logger.warning("could not enable SO_KEEPALIVE on the Postgres socket: %r", exc)
        return False
    options = tcp_keepalive_options(idle, interval, count)
    if hasattr(socket, "TCP_USER_TIMEOUT") and min(idle, interval, count) > 0:
        options[socket.TCP_USER_TIMEOUT] = (idle + interval * count) * 1000
    for option, value in options.items():
        if value <= 0:
            continue
        try:
            sock.setsockopt(socket.IPPROTO_TCP, option, value)
        except OSError as exc:
            logger.warning("could not set TCP keepalive option %s=%s: %r", option, value, exc)
    return True


def _socket_of(conn: asyncpg.Connection) -> socket.socket | None:
    transport = getattr(conn, "_transport", None)
    if transport is None:
        return None
    return cast("socket.socket | None", transport.get_extra_info("socket"))


def _max_pool_size() -> int:
    value = os.getenv(MAX_POOL_SIZE_VARIABLE)
    if value is None:
        return DEFAULT_MAX_POOL_SIZE
    try:
        size = int(value)
    except ValueError:
        size = 0
    if size < 1:
        raise ValueError(
            f"{MAX_POOL_SIZE_VARIABLE} must be a whole number of at least 1, got {value!r}"
        )
    return size


def _check_messages(messages: Sequence[str]) -> None:
    """Raise what Postgres would, but before any message is sent."""
    for position, message in enumerate(messages):
        try:
            size = len(message.encode())
        except UnicodeEncodeError:
            raise asyncpg.DataError(f"Message {position} cannot be encoded as UTF-8") from None
        if size > MAX_MESSAGE_SIZE:
            raise asyncpg.InvalidParameterValueError(
                f"Message {position} has {size} bytes, and Postgres takes {MAX_MESSAGE_SIZE}"
            )
        if "\0" in message:
            raise asyncpg.CharacterNotInRepertoireError(
                f"Message {position} contains a zero byte, which Postgres does not take"
            )


def _transactions(messages: Sequence[str]) -> Iterator[list[str]]:
    """Split messages so that none is twice in one transaction.

    Postgres delivers equal messages of one transaction only once.
    """
    transaction: dict[str, None] = {}
    for message in messages:
        if message in transaction or len(transaction) == MAX_TRANSACTION_MESSAGES:
            yield list(transaction)
            transaction = {}
        transaction[message] = None
    if transaction:
        yield list(transaction)


class _SharedPool:
    """The pool that every Broadcast of one URL uses within one event loop."""

    def __init__(self) -> None:
        self.opening = asyncio.Lock()
        self.pool: asyncpg.Pool | None = None


class PostgresBackend(BroadcastBackend):
    """Publish and listen through shared asyncpg connections."""

    # asyncpg pools and asyncio locks belong to the event loop they were made in.
    _pools: ClassVar[dict[tuple[asyncio.AbstractEventLoop, str], _SharedPool]] = {}

    def __init__(self, url: str) -> None:
        _check_authority(url)
        self._url = url
        self._dsn, self._keepalive = split_keepalive_options(url)
        self._max_pool_size = _max_pool_size()
        self._conn: asyncpg.pool.PoolConnectionProxy | None = None

    async def _init_connection(self, conn: asyncpg.Connection) -> None:
        """Asyncpg pool ``init`` hook: runs once for every new connection."""
        if not self._keepalive["keepalives"]:
            return
        sock = _socket_of(conn)
        if sock is None:
            logger.warning("asyncpg connection exposes no socket; TCP keepalive not applied")
            return
        apply_tcp_keepalive(
            sock,
            self._keepalive["keepalives_idle"],
            self._keepalive["keepalives_interval"],
            self._keepalive["keepalives_count"],
        )

    async def _get_pool(self) -> asyncpg.Pool:
        for key in list(self._pools):
            if key[0].is_closed():
                self._pools.pop(key, None)
        shared = self._pools.setdefault((asyncio.get_running_loop(), self._url), _SharedPool())
        async with shared.opening:
            if shared.pool is None:
                pool = await asyncpg.create_pool(
                    self._dsn,
                    min_size=min(MIN_POOL_SIZE, self._max_pool_size),
                    max_size=self._max_pool_size,
                    init=self._init_connection,
                    command_timeout=COMMAND_TIMEOUT,
                )
                shared.pool = cast("asyncpg.Pool", pool)
            return shared.pool

    @override
    async def connect(self) -> None:
        self._pool = await self._get_pool()
        conn = await self._pool.acquire()
        self._listen_queue: asyncio.Queue[Event | None] = asyncio.Queue()
        self._conn_lock = asyncio.Lock()
        self._listened = False
        conn.add_termination_listener(self._termination_listener)
        self._conn = conn

    @override
    async def disconnect(self) -> None:
        if self._conn is None:
            return
        conn, self._conn = self._conn, None
        try:
            conn.remove_termination_listener(self._termination_listener)
        except asyncpg.InterfaceError:
            # The connection was lost, so asyncpg already took it back.
            logger.debug("Postgres connection already released at disconnect")
            return
        try:
            async with asyncio.timeout(RELEASE_TIMEOUT), self._conn_lock:
                if self._listened:
                    # asyncpg warns of a connection that is released while it listens. One
                    # that only published is reset once, by the pool.
                    await conn.reset()
            await self._pool.release(conn, timeout=RELEASE_TIMEOUT)
        except (OSError, asyncpg.InterfaceError, asyncpg.PostgresError) as exc:
            with contextlib.suppress(asyncpg.InterfaceError):  # asyncpg closed it already
                conn.terminate()
            logger.warning(
                "Postgres did not reset a released connection, closed it: %s",
                type(exc).__name__,
            )
            await self._pool.expire_connections()

    @contextlib.asynccontextmanager
    async def _exclusive_connection(self) -> AsyncGenerator[asyncpg.pool.PoolConnectionProxy]:
        """Wait for the turn of an operation, because asyncpg refuses a second one meanwhile."""
        conn = self._conn
        if conn is None:
            raise asyncpg.InterfaceError("The Postgres backend is not connected")
        async with self._conn_lock:
            if self._conn is not conn:
                raise asyncpg.InterfaceError("The Postgres backend was disconnected")
            try:
                yield conn
            except TimeoutError:
                # The idle connections go to the same server, and may be as dead.
                await self._pool.expire_connections()
                raise TimeoutError(
                    f"Postgres did not answer within {COMMAND_TIMEOUT:g} s"
                ) from None
            except asyncpg.InternalClientError as error:
                # An operation between the server's goodbye and the end of the connection.
                # asyncpg closes the connection then, but tells no termination listener
                # and not the pool. terminate() does.
                conn.terminate()
                raise asyncpg.InterfaceError("The Postgres connection was lost") from error

    @override
    async def subscribe(self, channel: str) -> None:
        if len(channel.encode()) > MAX_CHANNEL_BYTES:
            raise ValueError(
                f"A Postgres channel name has at most {MAX_CHANNEL_BYTES} bytes, got {channel!r}"
            )
        async with self._exclusive_connection() as conn:
            self._listened = True
            await conn.add_listener(channel, self._listener)

    @override
    async def unsubscribe(self, channel: str) -> None:
        if self._conn is None:
            return
        try:
            async with self._exclusive_connection() as conn:
                await conn.remove_listener(channel, self._listener)
        except (TimeoutError, asyncpg.InterfaceError, asyncpg.PostgresConnectionError):
            # A lost connection listens to nothing, and asyncpg drops what still arrives
            # after a timeout.
            logger.debug("Postgres connection unavailable at unsubscribe")

    @override
    async def publish(self, channel: str, message: str) -> None:
        async with self._exclusive_connection() as conn:
            await conn.execute("SELECT pg_notify($1, $2);", channel, message)

    @override
    async def publish_many(self, channel: str, messages: Sequence[str]) -> None:
        _check_messages(messages)
        for transaction in _transactions(messages):
            async with self._exclusive_connection() as conn:
                await conn.execute(
                    "SELECT pg_notify($1, message) FROM unnest($2::text[]) AS message;",
                    channel,
                    transaction,
                )

    def _listener(self, _connection: object, _pid: int, channel: str, payload: str) -> None:
        self._listen_queue.put_nowait(Event(channel=channel, message=payload))

    async def _termination_listener(self, _connection: object) -> None:
        logger.warning("Lost the Postgres connection: ending its subscribers")
        # What ended this connection may be ending the idle ones, and the pool would hand
        # those out until it notices. Expired connections are replaced instead.
        await self._pool.expire_connections()
        self._listen_queue.put_nowait(None)

    @override
    async def next_published(self) -> Event | None:
        """Return the next event, or None once the connection is lost.

        Raises:
            TimeoutError: The server went silent.
        """
        while True:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(QUIET_SECONDS_BEFORE_CHECK):
                    return await self._listen_queue.get()
            await self._check_connection()

    async def _check_connection(self) -> None:
        """Raise TimeoutError when the server does not answer.

        TCP keepalive does not notice a server that went silent behind a proxy, because the
        proxy answers it.
        """
        conn = self._conn
        if conn is None or self._conn_lock.locked():
            # Disconnecting, or the operation in progress finds out.
            return
        try:
            async with self._exclusive_connection():
                await conn.execute("SELECT 1")
        except TimeoutError:
            if self._listen_queue.empty():
                # At once, or disconnect() would wait for this server too.
                conn.remove_termination_listener(self._termination_listener)
                conn.terminate()
                raise
            # What arrived meanwhile comes first. The next check, or the end of the
            # connection, ends the subscribers.
        except (asyncpg.PostgresError, asyncpg.InterfaceError):
            # An error is an answer too. If it says that the connection is lost, the
            # termination listener ends the subscribers.
            logger.debug("Postgres refused a check of the connection")
