import asyncio
import os
from unittest.mock import AsyncMock

import pytest
from redis.asyncio.client import PubSub
from redis.asyncio.connection import SSLConnection
from redis.exceptions import ConnectionError as RedisConnectionError

from broadcaster import Broadcast, BroadcastDisconnected
from broadcaster._backends.redis import RedisBackend
from broadcaster._base import Unsubscribed


@pytest.mark.parametrize(
    ("userinfo", "username"),
    [("user%40example", "user@example"), ("", None)],
)
async def test_redis_auth(
    monkeypatch: pytest.MonkeyPatch, userinfo: str, username: str | None
) -> None:
    monkeypatch.setattr(PubSub, "connect", AsyncMock())
    backend = RedisBackend(f"rediss://{userinfo}:pass%2Fword@localhost:6380")
    await backend.connect()
    try:
        pool = backend._client.connection_pool
        assert pool.connection_class is SSLConnection
        options = pool.connection_kwargs
        assert options["ssl_check_hostname"] is True
        assert options["username"] == username
        assert options["password"] == "pass/word"  # noqa: S105 - decoded URL fixture.
        assert options["port"] == 6380
        assert options["socket_keepalive"] is True
    finally:
        await backend.disconnect()


async def test_redis_connect_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = AsyncMock(side_effect=RedisConnectionError("service unavailable"))
    monkeypatch.setattr(PubSub, "connect", connect)
    with pytest.raises(RedisConnectionError, match="service unavailable"):
        await Broadcast("redis://localhost").connect()


@pytest.mark.integration
@pytest.mark.redis
async def test_redis_connection_loss_ends_all_subscriptions() -> None:
    url = os.getenv("BROADCASTER_REDIS_URL", "redis://localhost:6379")
    async with (
        Broadcast(url) as broadcast,
        broadcast.subscribe("first") as first,
        broadcast.subscribe("second") as second,
    ):
        assert isinstance(broadcast._backend, RedisBackend)
        connection = broadcast._backend._subscriber.connection
        assert connection is not None
        # Drop just this test's socket while the listener is reading from it.
        await connection.disconnect(nowait=True)
        async with asyncio.timeout(5):
            with pytest.raises(Unsubscribed):
                await first.get()
            assert [event async for event in second] == []

            with pytest.raises(BroadcastDisconnected):
                async with broadcast.subscribe("lost"):
                    pytest.fail("Subscription unexpectedly succeeded after socket loss")


@pytest.mark.integration
@pytest.mark.redis
async def test_redis_loss_during_unsubscribe(monkeypatch: pytest.MonkeyPatch) -> None:
    async def lose_connection(client: PubSub, *_channels: str) -> None:
        assert client.connection is not None
        await client.connection.disconnect(nowait=True)
        raise RedisConnectionError("lost connection during UNSUBSCRIBE")

    url = os.getenv("BROADCASTER_REDIS_URL", "redis://localhost:6379")
    async with Broadcast(url) as broadcast, broadcast.subscribe("other") as other:
        monkeypatch.setattr(PubSub, "unsubscribe", lose_connection)
        with pytest.raises(RuntimeError, match="application error"):
            async with broadcast.subscribe("chatroom"):
                raise RuntimeError("application error")
        async with asyncio.timeout(5):
            with pytest.raises(Unsubscribed):
                await other.get()
