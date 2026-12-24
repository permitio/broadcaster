import asyncio
import logging
import socket
from urllib.parse import unquote, urlparse

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from broadcaster._backends.base import BroadcastBackend, override
from broadcaster._base import Event

logger = logging.getLogger(__name__)


def _keepalive_options() -> dict[int, int]:
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
    return {
        option: value
        for option, value in (
            (idle, 30),
            (getattr(socket, "TCP_KEEPINTVL", None), 10),
            (getattr(socket, "TCP_KEEPCNT", None), 3),
        )
        if option is not None
    }


class RedisBackend(BroadcastBackend):
    """Redis pub/sub with explicit subscription loss and TLS for rediss URLs."""

    def __init__(self, url: str) -> None:
        self._url = urlparse(url)

    @override
    async def connect(self) -> None:
        self._client = Redis(
            host=self._url.hostname or "localhost",
            port=self._url.port or 6379,
            username=unquote(self._url.username) if self._url.username not in (None, "") else None,
            password=unquote(self._url.password) if self._url.password is not None else None,
            ssl=self._url.scheme == "rediss",
            ssl_check_hostname=True,
            decode_responses=True,
            protocol=2,
            socket_keepalive=True,
            socket_keepalive_options=_keepalive_options(),
            # Even a final retry calls redis-py's reconnect hook. A gap must be visible
            # to subscribers so the application can reconnect and resynchronize.
            retry=Retry(NoBackoff(), 0, supported_errors=()),
        )
        self._subscriber = self._client.pubsub()
        self._pending: dict[str, asyncio.Event] = {}
        self._lost = False
        try:
            await self._subscriber.connect()
        except BaseException:
            await self.disconnect()
            raise

    @override
    async def disconnect(self) -> None:
        try:
            await self._subscriber.aclose()
        finally:
            await self._client.aclose()

    @override
    async def subscribe(self, channel: str) -> None:
        # SUBSCRIBE sends a command but returns before Redis acknowledges it.
        # Wait for the reader to see that response before publishing on another socket.
        ready = asyncio.Event()
        self._pending[channel] = ready
        try:
            async with asyncio.timeout(10):
                await self._subscriber.subscribe(channel)
                await ready.wait()
            if self._lost:
                raise RedisConnectionError("Redis disconnected before acknowledging SUBSCRIBE")
        finally:
            del self._pending[channel]

    @override
    async def unsubscribe(self, channel: str) -> None:
        if self._lost:
            return
        try:
            await self._subscriber.unsubscribe(channel)
        except (RedisConnectionError, RedisTimeoutError):
            # A lost socket already removed the subscription. Let the listener end
            # the remaining subscriptions without masking an application exception.
            self._lost = True
            logger.debug("Redis connection lost during unsubscribe")

    @override
    async def publish(self, channel: str, message: str) -> None:
        await self._client.publish(channel, message)

    @override
    async def next_published(self) -> Event | None:
        try:
            while True:
                message = await self._subscriber.get_message(timeout=None)
                if message is None:
                    continue
                channel = message["channel"]
                if message["type"] == "subscribe" and channel in self._pending:
                    self._pending[channel].set()
                elif message["type"] == "message":
                    return Event(channel=channel, message=message["data"])
        except (RedisConnectionError, RedisTimeoutError):
            self._lost = True
            for ready in self._pending.values():
                ready.set()
            logger.warning("Redis subscriber connection lost; ending subscriptions")
            return None
