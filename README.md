# Broadcaster

Publish a message once and deliver it to everyone listening on a channel. Broadcaster gives
async Python applications the same API for in-memory events, Redis, PostgreSQL, Kafka and
Apache Pulsar. Use it to send live updates to connected WebSocket clients.

[Permit.io](https://www.permit.io/) maintains this fork of [Encode's Broadcaster][upstream].
Install [`permit-broadcaster`][pypi] and import `broadcaster`.

## Try it in memory

In a Python project, install the published package with [uv][uv].

```bash
uv add permit-broadcaster
```

Save this as `demo.py`. Subscribe before publishing so the listener is ready.

```python
import asyncio
import sys

from broadcaster import Broadcast


async def main() -> None:
    """Send an order update to a local subscriber."""
    async with Broadcast("memory://") as bus, bus.subscribe(channel="orders") as inbox:
        await bus.publish(channel="orders", message="Order 42 shipped")
        event = await inbox.get()
        sys.stdout.write(f"{event.channel} {event.message}\n")


asyncio.run(main())
```

Run `uv run demo.py`. It prints `orders Order 42 shipped`.

Use `async for event in inbox` to keep listening. Each subscriber receives its own copy
of the message. Leaving the block unsubscribes the listener and closes the connection.

## Run the chat example and tests

Broadcaster requires Python 3.11 or newer. Use the Python version in `.python-version`
for development. See the [upgrade guide][migration] for changes since 0.2.7.

```bash
git clone https://github.com/permitio/broadcaster.git
cd broadcaster
scripts/install
scripts/test
uv run --locked --all-extras uvicorn example.app:app
```

Open [the chat room](http://127.0.0.1:8000/) in two tabs, join under different names
and send a message. The [chat walkthrough][chat] shows how to connect a broker.
The default unit tests and chat run without Docker.

## Choose a backend

`memory://` shares events within one `Broadcast` instance. For multiple workers or
services, install the driver for a shared broker and pass its URL to `Broadcast`.
For example, `uv add 'permit-broadcaster[redis]'` installs Redis support. Every instance
that subscribes to a channel gets its messages.

| Backend | Extra | Local URL |
| --- | --- | --- |
| In memory | None | `memory://` |
| Redis Pub/Sub | `redis` | `redis://localhost:6379` |
| PostgreSQL LISTEN/NOTIFY | `postgres` | `postgres://localhost:5432/broadcaster` |
| Apache Kafka | `kafka` | `kafka://localhost:9092` |
| Apache Pulsar | `pulsar` | `pulsar://localhost:6650` |

Keep credentials in a secret manager and pass connection settings to the application at
runtime. Avoid logging broker URLs.

A channel name is a name on the broker: a Redis channel, a PostgreSQL channel, a Kafka or
Pulsar topic. When users of your application can choose one, check it against the channels
they may use. Otherwise they can listen to everything your broker account can read.

### Redis

```text
redis://user:password@cache.example.org:6379/0
rediss://user:password@cache.example.org:6379/0?ssl_ca_certs=/etc/ssl/redis-ca.pem
```

Use `rediss://` for TLS with certificate and hostname verification. Redis ACL users can
supply both username and password in the URL. Leave the username out
(`redis://:password@host`) for the default user. Percent-encode each component separately.
The default port is 6379 for both schemes.

The database number is selected on connect, but Redis Pub/Sub ignores it. A channel is
shared by all databases of a server, so give applications that share a server different
channel names.

A `rediss://` URL accepts these options, named as in redis-py.

| Option | Value |
| --- | --- |
| `ssl_ca_certs` | File with the certificate authorities to trust |
| `ssl_certfile`, `ssl_keyfile` | Client certificate and its key |
| `ssl_cert_reqs` | `required` (default), `optional`, or `none` for no verification |
| `ssl_check_hostname` | `false` to accept a certificate for another hostname |

`Broadcast(url)` raises `ValueError` for anything else in the URL.

`subscribe()` returns once Redis has confirmed it. When the subscriber connection is lost,
every subscriber ends. TCP keepalive (30 seconds idle, 10 between probes, 3 probes) and a
`PING` after 15 quiet seconds find a server that went silent within 25 seconds.

Publishing uses a connection of its own. Publishes at the same time do not wait for each
other's replies, and arrive in the order of the calls. If the connection breaks, a new one is
opened, and every message without a reply is sent again, once and in the same order. Those
that Redis had received already, up to about 1,000, are delivered twice.

A `publish()` raises `redis.exceptions.TimeoutError` when Redis does not take its message
within 10 seconds, or answers nothing for 10 seconds. The time that it waits behind other
messages does not count, but no call takes longer than 60 seconds. A received message that is
not UTF-8 text is skipped, with a warning in the log.

`CLIENT LIST` shows both connections with a `lib-name` such as
`redis-py(permit-broadcaster_v<version>)`. A server that refuses `CLIENT SETINFO` works without it.

### PostgreSQL

Both `postgres://` and `postgresql://` select this backend. SQLAlchemy URLs such as
`postgresql+psycopg://` work too, but the library always connects with asyncpg.

Every `Broadcast` with the same URL in one event loop shares a connection pool. The pool opens
2 connections and grows to at most 10. Set `BROADCASTER_PG_MAX_POOL_SIZE` to another positive
integer to change that limit. With 1 the pool opens 1 connection.

An open `Broadcast` holds one connection, on which it listens and publishes, until
`disconnect()`. When the limit is reached, `connect()` waits for another `Broadcast` to
disconnect. A process that listens with one and publishes with another needs a limit of at
least 2.

By default the connection uses TLS only if the server offers it, and does not verify the
server. Add `sslmode=verify-full` to require TLS and check the certificate and hostname.

```text
postgres://user:password@db.example.org/broadcaster?sslmode=verify-full&sslrootcert=/etc/ssl/pg-ca.pem
```

PostgreSQL limits a message to 7,999 bytes and a channel name to 63 bytes. `publish()` raises
an error for a longer one, and so does `subscribe()`.

The backend enables TCP keepalive to detect a silent peer during an idle `LISTEN`.
The defaults are 30 seconds of inactivity, 10 seconds between probes and three missed
probes where supported. On Linux the same time also limits how long sent data, such as a
publish, waits for an acknowledgement (`TCP_USER_TIMEOUT`). Tune these URL parameters or
use `?keepalives=0` to disable probes.

```text
postgres://localhost/broadcaster?keepalives_idle=60&keepalives_interval=15&keepalives_count=4
```

A proxy can answer these probes for a server that went silent. So after 15 seconds without a
message the backend also sends `SELECT 1`. If there is no answer within 10 seconds, every
subscriber ends with `BroadcastDisconnected`.

A `publish()` or `subscribe()` that Postgres does not answer within 10 seconds raises
`TimeoutError`. If Postgres does not answer the cancellation either, the connection is closed
10 seconds later and every subscriber ends. `connect()` gives up after 60 seconds.

### Kafka

Separate bootstrap servers with commas, as in `kafka://broker1:9092,broker2:9092`.
Set the following environment variables before constructing `Broadcast`.

- `KAFKA_SECURITY_PROTOCOL` defaults to `PLAINTEXT`. Choose `SSL` for TLS, `SASL_SSL`
  for SASL over TLS or `SASL_PLAINTEXT` for SASL without TLS.
- `KAFKA_SASL_MECHANISM` defaults to `PLAIN`. `SCRAM-SHA-256` and `SCRAM-SHA-512` work too.
  Supply `KAFKA_PLAIN_USERNAME` and `KAFKA_PLAIN_PASSWORD` for password authentication.
- `KAFKA_SSL_CAFILE` and `KAFKA_SSL_CAPATH` configure the trusted certificate authorities.
- `KAFKA_SSL_CERTFILE`, `KAFKA_SSL_KEYFILE` and `KAFKA_SSL_KEY_PASSWORD` configure a
  client certificate and key.

`subscribe()` returns once Kafka has assigned the topic, so messages published after it
arrive. A missing topic is created if the brokers allow it (`auto.create.topics.enable`).
Otherwise `subscribe()` fails after 40 seconds. A message that is not UTF-8 text is skipped.

Every channel that is added or left while others are open takes about 0.1 seconds, one after
the other. Use few channels, or another backend, when they change often.

A channel is a Kafka topic, so its name has 1 to 249 letters, digits, `.`, `_` and `-`.
`subscribe()` and `publish()` raise `ValueError` for any other.

See the [aiokafka API][aiokafka] for the underlying client options.
Keep the logger `aiokafka` at `INFO` or higher in production. `DEBUG` is for development only.

### Pulsar

A channel is a Pulsar topic. Each `Broadcast` has a reader of its own for it, which receives
what is published after `subscribe()` returned and leaves no subscription on the broker.
Messages of a partitioned topic are in order within a partition only.

After a lost connection the reader goes on where it was, and a message can arrive twice. With a
partitioned or a `non-persistent://` topic, messages published meanwhile can be missing. They
can also be missing after an interruption of a few minutes, because Pulsar may delete what no
subscription needs. Set a retention policy on the namespace to keep messages longer.

Each channel takes about 0.1 seconds to subscribe to, one after the other, and one thread
while it is open.

The backend connects without TLS or authentication, and uses only the host and port of the
URL. Credentials, a query or a fragment in it raise `ValueError`. `connect()` does not contact
the broker. The first `subscribe()` or `publish()` does, and fails within 30 seconds if there
is no answer.

The `pulsar` extra cannot be installed on Python 3.15, because `pulsar-client` has no build
for it yet.

## Publish several messages at once

`publish_some()` sends the first messages of a sequence to one channel in one go, and returns
how many it sent. Like `socket.send()`, it may send fewer than all, so call it again with the
rest.

```python
messages = ["Order 42 packed", "Order 42 shipped"]
while messages:
    sent = await bus.publish_some("orders", messages)
    messages = messages[sent:]
```

The messages arrive in their order, each as an event of its own. A call sends at most 1,000
messages and 1 MiB, and a larger message alone. A message that the broker cannot take ends a
call before it. Once it is the first one, `publish_some()` raises the error that `publish()`
raises for it.

An error means that no message is known to be sent. After a lost connection, a timeout or a
cancelled call, some may have been sent, and sending them again can deliver them twice.

| Backend | One call |
| --- | --- |
| Redis | One pipeline. If Redis refuses a message, it can still deliver those after it |
| PostgreSQL | One statement, which ends before a message that repeats an earlier one |
| Kafka | Batches of 16 KiB, one after another |
| Pulsar | Sends all before it waits for the answers |
| Your own backend | One message, unless it has a `publish_some()` |

A subclass of `Broadcast` that overrides `publish()` gets every message through it, one for
each call.

Kafka keeps the order within a partition. Each call uses one partition, chosen at random, so
the order between calls holds only in a topic with one partition. Many small calls at the same
time are slower than `publish()`, whose messages share batches.

## Keep up with the messages

Messages wait in memory until their subscriber reads them, without a limit. Subscribers of one
`Broadcast` share the text of a message. Read quickly and hand slow work to a task or a queue
with a limit of your own, or memory use grows for as long as messages arrive faster than you
read them.

## Handle an interrupted subscription

The Kafka and Pulsar clients reconnect by themselves. Subscribers wait until they do, for as long
as it takes and without an error, and then get the messages published meanwhile. The broker has
to have kept them; see [Pulsar](#pulsar) for when it may not.

Redis and PostgreSQL subscriptions end when their connection is lost. Whenever a `Broadcast`
stops receiving events, every subscriber gets its queued events first and then ends.

- The broker connection closed. `async for` finishes and `get()` raises `Unsubscribed`. A
  warning is logged.
- The backend failed. Both raise `BroadcastDisconnected` with the backend's error as its
  `__cause__`. The error is logged once, by its type.

From then on `subscribe()` raises `BroadcastDisconnected`, and so does `publish()` if the
`Broadcast` had subscribers. One that only publishes goes on for as long as its backend can,
and then raises it too. Call `connect()` again or make a new `Broadcast`, subscribe again and
refresh application state from its source of truth. Broadcaster does not replay events missed
during the gap.

```python
import asyncio
import sys

import asyncpg

from broadcaster import Broadcast

URL = "postgres://localhost:5432/broadcaster"


async def listen() -> None:
    """Print orders and connect again after every interruption."""
    while True:
        try:
            async with Broadcast(URL) as bus, bus.subscribe("orders") as inbox:
                async for event in inbox:
                    sys.stdout.write(f"{event.message}\n")
        except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError) as error:
            sys.stderr.write(f"Disconnected: {error!r}\n")
        await asyncio.sleep(1)
```

`BroadcastDisconnected` is a `ConnectionError`, and so an `OSError`. `connect()`,
`subscribe()` and `publish()` also raise the errors of the broker's driver, most of which
are not. Catch the base class of your driver too.

| Backend | Driver errors |
| --- | --- |
| Redis | `redis.exceptions.RedisError` |
| PostgreSQL | `asyncpg.PostgresError`, `asyncpg.InterfaceError` |
| Kafka | `aiokafka.errors.KafkaError` |
| Pulsar | `pulsar.PulsarException` |

`disconnect()` ends every subscriber and releases the backend. It does not raise the error
that ended the subscribers a second time. It also ends a `connect()` or `subscribe()` in
progress, which raises `BroadcastDisconnected`.

A connection belongs to the event loop that ran `connect()`. Using it from another loop raises
`RuntimeError`, so give each loop a `Broadcast` of its own. Once a loop has closed, `connect()`
opens a new connection in the next one.

## Project information

- [Development, integration tests and publishing][contributing]
- [Release history][changelog] and [upgrade guide][migration]
- [Report a security issue privately][security]
- [BSD 3-Clause license][license], copyright Encode OSS Ltd

Thanks to Tom Christie and the original [Broadcaster contributors][upstream].

[upstream]: https://github.com/encode/broadcaster
[pypi]: https://pypi.org/project/permit-broadcaster/
[uv]: https://docs.astral.sh/uv/
[chat]: https://github.com/permitio/broadcaster/blob/master/example/README.md
[aiokafka]: https://aiokafka.readthedocs.io/en/stable/api.html
[contributing]: https://github.com/permitio/broadcaster/blob/master/CONTRIBUTING.md
[changelog]: https://github.com/permitio/broadcaster/blob/master/CHANGELOG.md
[migration]: https://github.com/permitio/broadcaster/blob/master/MIGRATION.md
[security]: https://github.com/permitio/broadcaster/blob/master/SECURITY.md
[license]: https://github.com/permitio/broadcaster/blob/master/LICENSE.md
