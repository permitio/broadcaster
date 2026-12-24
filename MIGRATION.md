# Upgrading from 0.2.7 to the source tree

These notes describe changes on `master`. The [changelog](CHANGELOG.md) lists past versions.
The distribution name `permit-broadcaster`, import `broadcaster` and channel API stay the same.

## M01 · Python runtime

The source tree requires Python 3.11 or newer. Upgrade older Python environments before
installing from source. For development, start with the version in `.python-version` and
run `scripts/install`. Use [the contributor guide](CONTRIBUTING.md) for the locked test
environment and build commands.

## M02 · Redis connections

The `redis` extra now installs the async client from `redis`. If you pinned `asyncio-redis`
solely for Broadcaster, remove that direct dependency and regenerate your application
lockfile. Keep `redis://` for local plaintext connections. For TLS use `rediss://` with a
trusted certificate matching the hostname. Percent-encode usernames and passwords
separately before inserting them into a connection URL.

Treat the end of a Redis subscription as a possible delivery gap. After a disconnect,
exit the existing connection context, connect again, resubscribe and refresh your state.
Test a broker restart to confirm your application can recover.

## M03 · PostgreSQL pool size

`BROADCASTER_PG_MAX_POOL_SIZE` still defaults to 10. Smaller positive limits now also
cap the initial pool size. Allow one connection per open `Broadcast` instance using
the same PostgreSQL URL. The [keepalive options](README.md#postgresql)
remain available.

## M04 · Local development

Use `scripts/install` for the library and example. It reads `pyproject.toml` and `uv.lock`.
Replace local commands that read `requirements.txt` or run `setup.py` with the commands
in [CONTRIBUTING.md](CONTRIBUTING.md). Run `scripts/test` and the tests for each broker
your application uses.
