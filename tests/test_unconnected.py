"""Backends that are used before connect(), as only a caller without Broadcast can."""

import re
from collections.abc import Callable

import pytest

from broadcaster._backends.base import BroadcastBackend


def _postgres() -> BroadcastBackend:
    from broadcaster._backends.postgres import PostgresBackend  # noqa: PLC0415 - as below.

    return PostgresBackend("postgres://localhost/broadcaster")


def _pulsar() -> BroadcastBackend:
    # The driver has no wheel for every Python the unit tests run on.
    from broadcaster._backends.pulsar import PulsarBackend  # noqa: PLC0415

    return PulsarBackend("pulsar://localhost")


def _redis() -> BroadcastBackend:
    from broadcaster._backends.redis import RedisBackend  # noqa: PLC0415 - as above.

    return RedisBackend("redis://localhost")


BACKENDS = [
    pytest.param(_postgres, id="postgres"),
    pytest.param(_pulsar, id="pulsar", marks=[pytest.mark.integration, pytest.mark.pulsar]),
    pytest.param(_redis, id="redis"),
]
NOT_CONNECTED = re.compile("not connected", re.IGNORECASE)


@pytest.mark.parametrize("create", BACKENDS)
async def test_an_unconnected_backend_says_so(create: Callable[[], BroadcastBackend]) -> None:
    backend = create()
    with pytest.raises(Exception, match=NOT_CONNECTED):
        await backend.subscribe("chatroom")
    with pytest.raises(Exception, match=NOT_CONNECTED):
        await backend.publish("chatroom", "hello")


@pytest.mark.parametrize("create", BACKENDS)
async def test_cleaning_up_an_unconnected_backend_does_nothing(
    create: Callable[[], BroadcastBackend],
) -> None:
    backend = create()
    await backend.unsubscribe("chatroom")
    await backend.disconnect()
