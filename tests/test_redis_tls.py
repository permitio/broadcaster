"""Redis connections with TLS, an ACL user and a database, against real servers."""

import asyncio
import gc
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from redis.exceptions import AuthenticationError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from broadcaster import Broadcast
from broadcaster._backends import redis as redis_backend
from tests.helpers import receive, within
from tests.redis_server import RedisServer, run_redis

pytestmark = [pytest.mark.integration, pytest.mark.redis]

OPENSSL_CONFIG = """
[req]
distinguished_name = name
prompt = no
[name]
CN = broadcaster test
[ca]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
[leaf]
basicConstraints = CA:FALSE
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
subjectAltName = DNS:localhost
"""


class Certificates:
    """A certificate authority, and a certificate of it for the host name localhost."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        (folder / "openssl.cnf").write_text(OPENSSL_CONFIG)
        self.ca = self._make("ca", "ca", ["-signkey", "ca.key"])
        signed_by_ca = ["-CA", "ca.crt", "-CAkey", "ca.key", "-set_serial", "2"]
        self.leaf = self._make("leaf", "leaf", signed_by_ca)
        self.leaf_key = folder / "leaf.key"
        # The Redis in the container runs as another user.
        self.leaf_key.chmod(0o644)

    def _make(self, name: str, extensions: str, signer: list[str]) -> Path:
        config = ["-config", "openssl.cnf"]
        key = ["-newkey", "rsa:2048", "-nodes", "-keyout", f"{name}.key"]
        self._openssl("req", "-new", *config, *key, "-out", f"{name}.csr")
        source = ["-req", "-in", f"{name}.csr", "-days", "2", "-sha256"]
        extension = ["-extfile", "openssl.cnf", "-extensions", extensions]
        self._openssl("x509", *source, *signer, *extension, "-out", f"{name}.crt")
        return self._folder / f"{name}.crt"

    def _openssl(self, *args: str) -> None:
        done = subprocess.run(  # noqa: S603 - fixed commands, no shell.
            ["openssl", *args],  # noqa: S607 - where openssl is depends on the machine.
            cwd=self._folder,
            capture_output=True,
            check=False,
            text=True,
        )
        assert done.returncode == 0, f"openssl {args[0]} failed: {done.stderr}"


@pytest.fixture(scope="module")
def certificates(tmp_path_factory: pytest.TempPathFactory) -> Certificates:
    return Certificates(tmp_path_factory.mktemp("certificates"))


@pytest.fixture(scope="module")
def tls_server(certificates: Certificates) -> Iterator[RedisServer]:
    options = "--port 0 --tls-port 6379 --tls-cert-file leaf.crt --tls-key-file leaf.key"
    client = "-h localhost --tls --cacert ca.crt --cert leaf.crt --key leaf.key"
    with run_redis(
        *options.split(),
        *["--tls-ca-cert-file", "ca.crt", "--tls-auth-clients", "optional"],
        cli_options=client.split(),
        files=[certificates.ca, certificates.leaf, certificates.leaf_key],
    ) as server:
        yield server


@pytest.fixture(scope="module")
def server() -> Iterator[RedisServer]:
    with run_redis() as server:
        yield server


async def _assert_works(url: str) -> None:
    async with Broadcast(url) as broadcast, broadcast.subscribe("chatroom") as subscriber:
        await broadcast.publish("chatroom", "hello")
        assert await receive(subscriber, 1) == ["hello"]


async def _assert_does_not_connect(url: str) -> None:
    with pytest.raises(RedisConnectionError):
        await Broadcast(url).connect()


async def test_tls_with_verified_certificate(
    tls_server: RedisServer, certificates: Certificates
) -> None:
    await _assert_works(f"rediss://localhost:{tls_server.port}?ssl_ca_certs={certificates.ca}")


async def test_tls_refuses_an_unknown_authority(tls_server: RedisServer) -> None:
    await _assert_does_not_connect(f"rediss://localhost:{tls_server.port}")
    await _assert_works(f"rediss://localhost:{tls_server.port}?ssl_cert_reqs=none")


async def test_tls_refuses_another_host_name(
    tls_server: RedisServer, certificates: Certificates
) -> None:
    url = f"rediss://127.0.0.1:{tls_server.port}?ssl_ca_certs={certificates.ca}"
    await _assert_does_not_connect(url)
    await _assert_works(f"{url}&ssl_check_hostname=false")


async def test_tls_does_not_fall_back_to_plain_text(
    server: RedisServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redis_backend, "CONNECT_TIMEOUT_SECONDS", 0.5)
    # A Redis without TLS waits for the rest of what it takes for a command.
    with pytest.raises(RedisTimeoutError):
        await Broadcast(f"rediss://localhost:{server.port}").connect()


async def test_tls_client_certificate(tls_server: RedisServer, certificates: Certificates) -> None:
    url = f"rediss://localhost:{tls_server.port}?ssl_ca_certs={certificates.ca}"
    tls_server.cli("CONFIG", "SET", "tls-auth-clients", "yes")
    try:
        await _assert_does_not_connect(url)
        await _assert_works(
            f"{url}&ssl_certfile={certificates.leaf}&ssl_keyfile={certificates.leaf_key}"
        )
    finally:
        tls_server.cli("CONFIG", "SET", "tls-auth-clients", "optional")


async def test_tls_disconnect_does_not_wait_for_a_silent_redis(
    tls_server: RedisServer, certificates: Certificates, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redis_backend, "CLOSE_TIMEOUT_SECONDS", 0.2)
    broadcast = Broadcast(f"rediss://localhost:{tls_server.port}?ssl_ca_certs={certificates.ca}")
    await broadcast.connect()
    async with broadcast.subscribe("chatroom"):
        pass
    tls_server.pause()
    try:
        await within(broadcast.disconnect(), 2)
    finally:
        tls_server.unpause()


@pytest.mark.parametrize("silent", [False, True])
def test_tls_disconnect_leaves_no_open_socket(
    tls_server: RedisServer,
    certificates: Certificates,
    monkeypatch: pytest.MonkeyPatch,
    silent: bool,  # noqa: FBT001 - a parameter of the test.
) -> None:
    """The loop ends right after it, and Python warns of a socket that is still open."""
    monkeypatch.setattr(redis_backend, "CLOSE_TIMEOUT_SECONDS", 0.2)

    async def connect_and_disconnect() -> None:
        url = f"rediss://localhost:{tls_server.port}?ssl_ca_certs={certificates.ca}"
        broadcast = Broadcast(url)
        await broadcast.connect()
        async with broadcast.subscribe("chatroom"):
            pass
        if silent:
            tls_server.pause()
        await within(broadcast.disconnect(), 2)

    try:
        asyncio.run(connect_and_disconnect())
    finally:
        if silent:
            tls_server.unpause()
    gc.collect()


async def test_acl_user_and_database(tls_server: RedisServer, certificates: Certificates) -> None:
    tls_server.cli("ACL", "SETUSER", "app:team", "on", ">p@ss", "~*", "&*", "+@all")
    address = f"localhost:{tls_server.port}/1?ssl_ca_certs={certificates.ca}"
    async with (
        Broadcast(f"rediss://app%3Ateam:p%40ss@{address}") as broadcast,
        broadcast.subscribe("chatroom") as subscriber,
    ):
        for kind in ("normal", "pubsub"):
            clients = tls_server.cli("CLIENT", "LIST", "TYPE", kind).splitlines()
            ours = [client for client in clients if " user=app:team " in client]
            assert len(ours) == 1
            assert " db=1 " in ours[0]
        await broadcast.publish("chatroom", "hello")
        assert await receive(subscriber, 1) == ["hello"]


def test_refused_login_leaves_no_open_socket(
    tls_server: RedisServer, certificates: Certificates
) -> None:
    url = f"rediss://nobody:wrong@localhost:{tls_server.port}?ssl_ca_certs={certificates.ca}"
    # The end of the loop does not always come before the end of the TLS goodbye.
    for _ in range(20):
        with pytest.raises(AuthenticationError):
            asyncio.run(Broadcast(url).connect())
    gc.collect()


async def test_channels_are_shared_by_all_databases(server: RedisServer) -> None:
    async with (
        Broadcast(f"{server.url}/1") as one,
        Broadcast(f"{server.url}/2") as two,
        one.subscribe("chatroom") as subscriber,
    ):
        await two.publish("chatroom", "hello")
        assert await receive(subscriber, 1) == ["hello"]
