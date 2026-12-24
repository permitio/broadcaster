"""What Broadcast says about a URL it cannot use."""

import sys

import pytest

from broadcaster import Broadcast

# Choosing the Pulsar backend imports its driver, which only the integration tests have
# on every Python.
needs_pulsar = [pytest.mark.integration, pytest.mark.pulsar]


@pytest.mark.parametrize(
    "url",
    [
        "redis://alice:hunter\u21002@localhost",
        "postgres://alice:hunter2@[localhost/db",
        pytest.param("pulsar://alice:hunter/2@localhost", marks=needs_pulsar),
        pytest.param("pulsar://alice:hunter2@localhost:99999", marks=needs_pulsar),
    ],
)
def test_an_invalid_url_is_refused_without_repeating_it(url: str) -> None:
    with pytest.raises(ValueError, match="is not valid") as raised:
        Broadcast(url)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert "alice" not in str(raised.value)
    assert "hunter" not in str(raised.value)


@pytest.mark.parametrize(
    ("url", "backend", "driver", "extra"),
    [
        ("redis://localhost", "redis", "redis.asyncio", "redis"),
        ("rediss://localhost", "redis", "redis.asyncio", "redis"),
        ("postgres://localhost/db", "postgres", "asyncpg", "postgres"),
        ("postgresql://localhost/db", "postgres", "asyncpg", "postgres"),
        ("kafka://localhost", "kafka", "aiokafka", "kafka"),
        ("pulsar://localhost", "pulsar", "pulsar", "pulsar"),
    ],
)
def test_a_missing_driver_names_the_extra_to_install(
    monkeypatch: pytest.MonkeyPatch, url: str, backend: str, driver: str, extra: str
) -> None:
    monkeypatch.delitem(sys.modules, f"broadcaster._backends.{backend}", raising=False)
    monkeypatch.setitem(sys.modules, driver, None)
    with pytest.raises(ModuleNotFoundError, match=rf"permit-broadcaster\[{extra}\]") as raised:
        Broadcast(url)
    assert raised.value.name == driver
