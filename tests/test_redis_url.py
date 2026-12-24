"""What the parts of a Redis URL mean (no server needed)."""

import re
from typing import Any

import pytest

from broadcaster import Broadcast
from broadcaster._backends.redis import connection_options

PRIVATE = "s3cret"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("redis://", {}),
        ("redis://cache.example", {"host": "cache.example"}),
        ("redis://cache.example:7000/", {"host": "cache.example", "port": 7000}),
        ("redis://[::1]:7000", {"host": "::1", "port": 7000}),
        ("redis://localhost/3", {"db": 3}),
        ("redis://:pw@localhost", {"password": "pw"}),
        ("redis://:@localhost", {}),
        ("redis://app:pw@localhost/1", {"username": "app", "password": "pw", "db": 1}),
        ("redis://app%3Ateam:pw@localhost", {"username": "app:team", "password": "pw"}),
        ("redis://:p%40ss%2F%25zz@localhost", {"password": "p@ss/%zz"}),
        ("redis://:p@ss:word@localhost", {"password": "p@ss:word"}),
    ],
)
def test_url_parts(url: str, expected: dict[str, Any]) -> None:
    defaults = {"host": "localhost", "port": 6379, "username": None, "password": None, "db": 0}
    assert connection_options(url) == {**defaults, **expected}


@pytest.mark.parametrize(
    ("query", "cert_reqs", "check_hostname"),
    [
        ("", "required", True),
        ("?ssl_cert_reqs=required", "required", True),
        ("?ssl_check_hostname=false", "required", False),
        ("?ssl_check_hostname=True", "required", True),
        ("?ssl_cert_reqs=optional", "optional", True),
        ("?ssl_cert_reqs=none", "none", False),
        ("?ssl_cert_reqs=none&ssl_check_hostname=no", "none", False),
    ],
)
def test_tls_verification(query: str, cert_reqs: str, *, check_hostname: bool) -> None:
    options = connection_options(f"rediss://localhost{query}")
    assert options["ssl_cert_reqs"] == cert_reqs
    assert options["ssl_check_hostname"] is check_hostname


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        (f"redis://:{PRIVATE}@localhost:port", "port"),
        (f"redis://:{PRIVATE}@localhost:70000", "port"),
        (f"redis://user:{PRIVATE}", "port"),
        (f"redis://:{PRIVATE}@localhost:0", "port"),
        (f"redis://:{PRIVATE}%E9@localhost", "UTF-8"),
        (f"redis://{PRIVATE}%E9:pw@localhost", "UTF-8"),
        (f"redis://:{PRIVATE}/tail@localhost", "'@' after its host"),
        (f"redis://:{PRIVATE}?tail@localhost", "'@' after its host"),
        (f"redis://:{PRIVATE}#tail@localhost", "'@' after its host"),
        (f"redis://:12/{PRIVATE}@localhost", "'@' after its host"),
        (f"redis://:{PRIVATE}@localhost#fragment", "fragment"),
        (f"redis://:{PRIVATE}@localhost/name", "database"),
        (f"redis://:{PRIVATE}@localhost/-1", "database"),
        (f"redis://:{PRIVATE}@localhost/1/2", "database"),
        (f"redis://:{PRIVATE}@localhost?retry_on_timeout=true", "retry_on_timeout"),
        (f"redis://:{PRIVATE}@localhost?password={PRIVATE}", "password"),
        (f"redis://:{PRIVATE}@localhost?ssl_cert_reqs=none", "rediss://"),
        (f"rediss://:{PRIVATE}@localhost?ssl_cert_reqs=CERT_NONE", "ssl_cert_reqs"),
        (f"rediss://:{PRIVATE}@localhost?ssl_check_hostname=maybe", "ssl_check_hostname"),
        (
            f"rediss://:{PRIVATE}@localhost?ssl_cert_reqs=none&ssl_check_hostname=true",
            "ssl_check_hostname",
        ),
        (f"rediss://:{PRIVATE}@localhost?ssl_ca_certs=", "ssl_ca_certs"),
        (f"rediss://:{PRIVATE}@localhost?ssl_ca_certs=/no/file", "ssl_ca_certs=/no/file"),
        (f"rediss://:{PRIVATE}@localhost?ssl_certfile={__file__}", f"ssl_certfile={__file__}"),
        (f"rediss://:{PRIVATE}@localhost?ssl_keyfile=/no/such/file", "ssl_certfile"),
    ],
)
def test_url_that_cannot_be_honoured_is_refused(url: str, reason: str) -> None:
    with pytest.raises(ValueError, match=re.escape(reason)) as refusal:
        Broadcast(url)
    error: BaseException | None = refusal.value
    while error is not None:
        assert PRIVATE not in str(error)
        error = error.__cause__ or error.__context__
