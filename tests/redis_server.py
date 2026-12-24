"""A Redis server of our own, in a container, that a test may kill, pause or restart."""

import functools
import socket
import subprocess
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

REPOSITORY = Path(__file__).parent.parent
CONTAINER_DIR = "/data"
START_TIMEOUT_SECONDS = 30


def _run_docker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed commands, no shell.
        ["docker", *args],  # noqa: S607 - where docker is depends on the machine.
        cwd=REPOSITORY,
        capture_output=True,
        check=False,
        text=True,
    )


def _docker(*args: str) -> str:
    done = _run_docker(*args)
    assert done.returncode == 0, f"docker {args[0]} failed: {done.stderr}"
    return done.stdout.strip()


@functools.cache
def _image() -> str:
    """The image that docker-compose.yaml pins for the shared Redis."""
    return _docker("compose", "config", "--images", "redis")


def free_port() -> int:
    """A port that nothing listens on."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        assert isinstance(port, int)
        return port


class RedisServer:
    def __init__(self, name: str, port: int, cli_options: Sequence[str] = ()) -> None:
        self.name = name
        self.port = port
        self._cli_options = list(cli_options)

    @property
    def url(self) -> str:
        return f"redis://localhost:{self.port}"

    def cli(self, *command: str, password: str | None = None) -> str:
        """Run a command as the default user and return Redis' reply."""
        auth = ["--no-auth-warning", "-a", password] if password is not None else []
        return _docker("exec", self.name, "redis-cli", *self._cli_options, *auth, *command)

    def client_count(self, kind: str) -> int:
        """How many clients of ``kind`` are connected, the one that asks left out."""
        clients = self.cli("CLIENT", "LIST", "TYPE", kind).splitlines()
        return len([client for client in clients if client and "cmd=client|list" not in client])

    def pause(self) -> None:
        """Make the server silent: its connections stay open and nothing answers."""
        _docker("pause", self.name)

    def unpause(self) -> None:
        _docker("unpause", self.name)

    def kill(self) -> None:
        """End the server without a goodbye, also while it is paused."""
        _docker("kill", self.name)

    def stop(self) -> None:
        _docker("stop", "--time", "1", self.name)

    def start(self) -> None:
        _docker("start", self.name)
        self.wait_until_ready()

    def wait_until_ready(self) -> None:
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            ping = _run_docker("exec", self.name, "redis-cli", *self._cli_options, "PING")
            if "PONG" in ping.stdout:
                return
            time.sleep(0.1)
        raise AssertionError(f"Redis did not start within {START_TIMEOUT_SECONDS} s")


@contextmanager
def run_redis(
    *server_options: str,
    container_port: int = 6379,
    cli_options: Sequence[str] = (),
    files: Sequence[Path] = (),
) -> Generator[RedisServer]:
    """Run a Redis server with ``files`` in its working directory until the block ends."""
    server = RedisServer(f"broadcaster-test-{uuid4().hex}", free_port(), cli_options)
    publish = f"127.0.0.1:{server.port}:{container_port}"
    create = ("create", "--name", server.name, "-p", publish)
    _docker(*create, _image(), "redis-server", *server_options)
    try:
        for file in files:
            _docker("cp", str(file), f"{server.name}:{CONTAINER_DIR}/{file.name}")
        server.start()
        yield server
    finally:
        _docker("rm", "--force", "--volumes", server.name)
