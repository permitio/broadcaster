# Upgrading from 0.2.7 to 0.3.0

The [changelog](CHANGELOG.md) lists every version.
The distribution name `permit-broadcaster`, import `broadcaster` and channel API stay the same.

## M01 · Python runtime

Version 0.3.0 requires Python 3.11 or newer. Upgrade older Python environments before
installing it. For development, start with the version in `.python-version` and
run `scripts/install`. Use [the contributor guide](CONTRIBUTING.md) for the locked test
environment and build commands.

## M02 · Redis connections

The `redis` extra now installs the async client from `redis`. If you pinned `asyncio-redis`
solely for Broadcaster, remove that direct dependency and regenerate your application
lockfile. Keep `redis://` for local plaintext connections. For TLS use `rediss://` with a
trusted certificate matching the hostname. Percent-encode usernames and passwords
separately before inserting them into a connection URL.

Check that Redis accepts every part of your URL.

- The username must be one that Redis knows. Leave it out for the default user.
- The password was sent as written in the URL. It is now percent-decoded, so write a `%` in
  it as `%25`. Leave the password out for a Redis that has none.
- The path is the database number, and that database must exist.
- `rediss://` needs a port that speaks TLS, and checks the certificate. Use `redis://` for a
  port without TLS.
- Anything else, such as an unknown query option, raises `ValueError`.

`connect()` raises an error when it cannot reach Redis. Version 0.2.7 kept trying until Redis
answered, so an application that may start before Redis now has to try again itself. Errors
from Redis are those of `redis.exceptions`, no longer of `asyncio_redis.exceptions`.

Treat the end of a Redis subscription as a possible delivery gap. After a disconnect,
exit the existing connection context, connect again, resubscribe and refresh your state.
Test a broker restart to confirm your application can recover.

## M03 · PostgreSQL pool size

`BROADCASTER_PG_MAX_POOL_SIZE` still defaults to 10. The pool now opens 2 connections
instead of 10, or 1 with a limit of 1, and each event loop has a pool of its own. A value
that is not a positive integer raises `ValueError`. Allow one connection per open `Broadcast`
instance using the same PostgreSQL URL. The [keepalive options](README.md#postgresql)
remain available.

## M04 · Local development

Use `scripts/install` for the library and example. It reads `pyproject.toml` and `uv.lock`.
Replace local commands that read `requirements.txt` or run `setup.py` with the commands
in [CONTRIBUTING.md](CONTRIBUTING.md). Run `scripts/test` and the tests for each broker
your application uses.

## M05 · Interrupted subscriptions

When a backend fails, subscribers no longer wait forever. `get()` and `async for` raise
`BroadcastDisconnected`, and so do `subscribe()` and `publish()` afterwards. A closed
connection still ends `async for` and raises `Unsubscribed` from `get()`. Handle both by
connecting and subscribing again, as in
[the README example](README.md#handle-an-interrupted-subscription). `BroadcastDisconnected`
is a `ConnectionError`, so an `except OSError` handles it.

`disconnect()` now ends the subscribers that still wait, and does not raise the error that
ended them earlier. Calling `connect()` on a connected `Broadcast` and `disconnect()` on one
that is not connected do nothing.

Call `connect()` first. Before it, `subscribe()` and `publish()` raise `BroadcastDisconnected`
with every backend. With `memory://`, version 0.2.7 accepted a `subscribe()` before it.

## M06 · Kafka credentials

`Broadcast` refuses a Kafka URL with credentials in it. Set `KAFKA_PLAIN_USERNAME` and
`KAFKA_PLAIN_PASSWORD` instead. `subscribe()` now waits until Kafka has assigned the topic,
and fails after 40 seconds for a topic that does not exist and cannot be created.

## M07 · Custom backends

A subclass of `BroadcastBackend` must implement all of its methods. `next_published()` returns
`None` when its connection is closed and raises when the backend failed. `disconnect()` is
also called after `connect()` failed.
