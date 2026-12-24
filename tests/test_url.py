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
        "postgres://alice:hunter#2@localhost/db",
        "postgres://alice:hunter/2@localhost/db",
        "postgres://alice:hunter?2@localhost/db",
        "postgres://alice:12#hunter@localhost/db",
        "postgres://alice:hunter@2@localhost/db",
        "postgres://alice:hunter2@one:5432,two:port/db",
        "postgresql+asyncpg://alice:hunter#2@localhost/db",
        pytest.param("pulsar://alice:hunter/2@localhost", marks=needs_pulsar),
        pytest.param("pulsar://alice:12/hunter@localhost", marks=needs_pulsar),
        pytest.param("pulsar://alice:hunter2@localhost", marks=needs_pulsar),
        pytest.param("pulsar://localhost?token=hunter2", marks=needs_pulsar),
        pytest.param("pulsar://localhost#hunter2", marks=needs_pulsar),
        pytest.param("pulsar://localhost:99999", marks=needs_pulsar),
    ],
)
def test_an_invalid_url_is_refused_without_repeating_it(url: str) -> None:
    with pytest.raises(ValueError, match="is not valid") as raised:
        Broadcast(url)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert "alice" not in str(raised.value)
    assert "hunter" not in str(raised.value)


@pytest.mark.parametrize("password", ["hunter2", "hunter#2", "hunter/2", "hunter?2", "12/hunter"])
def test_credentials_in_a_kafka_url_are_refused(password: str) -> None:
    with pytest.raises(ValueError, match="KAFKA_PLAIN_PASSWORD") as raised:
        Broadcast(f"kafka://alice:{password}@localhost:9092")
    assert "alice" not in str(raised.value)
    assert "hunter" not in str(raised.value)


@pytest.mark.parametrize(
    "url",
    [
        "postgres://",
        "postgres:///db?host=/tmp&user=alice@tenant",
        "postgres://alice%40tenant:p%23%2F%3F%40@localhost/db@tenant?application_name=a@b",
        "postgresql://alice:hunter2@one:5432,two:5433,three/db#fragment",
        "postgres://[::1]:5432/db",
        "postgres://%2Ftmp%2Fsockets:5432/db",
        "kafka://one:9092,two:9092/",
        pytest.param("pulsar://localhost:6650/", marks=needs_pulsar),
    ],
)
def test_an_unusual_but_valid_url_is_accepted(url: str) -> None:
    Broadcast(url)


@pytest.mark.parametrize("scheme", ["postgres", "postgresql"])
@pytest.mark.parametrize("driver", ["asyncpg", "psycopg", "psycopg2"])
def test_only_the_sqlalchemy_driver_is_taken_out_of_a_postgres_url(
    monkeypatch: pytest.MonkeyPatch, scheme: str, driver: str
) -> None:
    urls: list[str] = []
    monkeypatch.setattr("broadcaster._backends.postgres.PostgresBackend", urls.append)
    rest = "://al%2Bice:p%40+ss@one:5432,two/d%20b?options=-c%20a%3Db+c&host=/x#+f"
    Broadcast(f"{scheme}+{driver}{rest}")
    assert urls == [scheme + rest]


@pytest.mark.parametrize(
    "scheme", ["mysql", "mysql+asyncpg", "redis+asyncpg", "postgresql+", "postgresql+a+b"]
)
def test_an_unknown_scheme_is_refused(scheme: str) -> None:
    with pytest.raises(ValueError, match="Unsupported backend") as raised:
        Broadcast(f"{scheme}://alice:hunter2@localhost/db")
    assert "alice" not in str(raised.value)
    assert "hunter2" not in str(raised.value)


@pytest.mark.parametrize(
    ("url", "backend", "driver", "extra"),
    [
        ("redis://localhost", "redis", "redis.asyncio", "redis"),
        ("rediss://localhost", "redis", "redis.asyncio", "redis"),
        ("postgres://localhost/db", "postgres", "asyncpg", "postgres"),
        ("postgresql://localhost/db", "postgres", "asyncpg", "postgres"),
        ("postgresql+psycopg://localhost/db", "postgres", "asyncpg", "postgres"),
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
