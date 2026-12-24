# Upgrading from 0.2.7 to 0.3.0

The distribution name `permit-broadcaster`, the import `broadcaster` and the channel API stay the
same, and so do the channel names and messages on the broker. Instances of both versions can
share a broker, so you can upgrade them one by one. With Pulsar, read
[M06](#m06--pulsar-subscriptions) before you do.

If your application uses `fastapi-websocket-pubsub`, upgrade that to 2.0 together with this
release. An older one does not subscribe again after its subscriber ends, and with Redis a
subscriber now ends when its connection is lost. If you cannot upgrade it yet, pin
`permit-broadcaster==0.2.7`. Without the pin you can get the new version, because
`fastapi-websocket-pubsub` 0.3.0 to 0.3.2 and 0.3.6 to 1.0.1 accept it.

The steps are in the order in which an application needs them. The first three can stop it from
starting. The [changelog](CHANGELOG.md) lists every change.

## M01 · Python and drivers

Use Python 3.11 or newer. The extras now have minimum versions, so raise the pin of an older
driver and regenerate your lockfile.

| Extra | Driver |
| --- | --- |
| `redis` | `redis` 8.2.0, in place of `asyncio-redis` |
| `postgres` | `asyncpg` 0.32.0 |
| `kafka` | `aiokafka` 0.9.0 |
| `pulsar` | `pulsar-client` 3.9.0, which has no build for Python 3.15 yet |

- If you pinned `asyncio-redis` only for Broadcaster, remove it.
- The `pulsar` extra no longer installs `anyio`. Add it to your own dependencies if you import it.
- The `test` extra is gone. Add `pytest`, `pytest-asyncio` and `pytest-timeout` to your own
  development dependencies if you installed them with it.

## M02 · URLs and settings

`Broadcast(url)` checks the URL and the settings, and raises `ValueError` for what it cannot use.

Check that Redis accepts every part of your URL.

- The username must be one that Redis knows. Leave it out for the default user.
- The password was sent as written in the URL. It is now percent-decoded, so write a `%` in
  it as `%25`. Leave the password out for a Redis that has none.
- The path is the database number, and that database must exist.
- `rediss://` needs a port that speaks TLS, and checks the certificate. Use `redis://` for a
  port without TLS.
- Of the query options, only the [TLS options](README.md#redis) of `rediss://` are accepted.

For the other backends, check these.

- PostgreSQL: percent-encode `/`, `?`, `#` and `@` in the username and the password.
  `BROADCASTER_PG_MAX_POOL_SIZE` must be a positive integer.
- Kafka: set `KAFKA_PLAIN_USERNAME` and `KAFKA_PLAIN_PASSWORD`. A URL with credentials is refused.
  With `SSL` or `SASL_SSL`, the files that the `KAFKA_SSL_` variables name must be readable.
- Pulsar: use only a host and a port. A URL with credentials, a query or a fragment is refused.

## M03 · Connecting

- Call `connect()`, or enter `async with`, before `subscribe()` and `publish()`. Until then both
  raise `BroadcastDisconnected`. With `memory://`, version 0.2.7 accepted a `subscribe()` before it.
- Retry `connect()` if your application can start before Redis. It raises an error when it cannot
  reach Redis, where 0.2.7 kept trying until Redis answered.
- Use one `Broadcast` for each event loop. A connected one raises `RuntimeError` when it is used
  from another loop that is open.
- Expect `BroadcastDisconnected` from a `connect()` that a `disconnect()` overtakes.
- `connect()` on a connected `Broadcast` and `disconnect()` on one that is not connected do nothing.

A PostgreSQL pool opens 2 connections instead of 10, or 1 with a limit of 1, and each event loop
has a pool of its own. The limit still defaults to 10. Allow one connection for each open
`Broadcast` with the same URL.

## M04 · Interrupted subscriptions

When a backend fails, `get()` and `async for` now raise `BroadcastDisconnected`. A closed
connection still ends `async for` and raises `Unsubscribed` from `get()`. Handle both: connect
again, subscribe again and refresh your state, because messages were missed meanwhile.
[The README example](README.md#handle-an-interrupted-subscription) shows how. Restart your
broker once to confirm that your application recovers.

`disconnect()` now ends the subscribers that still wait. It does not raise the error that ended
them earlier, so handle that error where you read the messages.

## M05 · Errors and time limits

`BroadcastDisconnected` is a `ConnectionError`, so an `except OSError` handles it. Most errors of
the drivers are not, and [the README](README.md#handle-an-interrupted-subscription) names their
base classes. Those of Redis are in `redis.exceptions`, no longer in `asyncio_redis.exceptions`.

- `publish()` raises `BroadcastDisconnected` once a `Broadcast` that had subscribers stopped
  receiving. When a `publish()` fails because the connection was lost or disconnected, the
  driver's error is the `__cause__`.
- With Redis and PostgreSQL, `subscribe()` and `publish()` give up after 10 seconds without an
  answer. They raise `redis.exceptions.TimeoutError` and `TimeoutError`. A message whose
  `publish()` timed out may still have been sent.
- With PostgreSQL, a connected `Broadcast` sends `SELECT 1` after 15 seconds without a message, so
  expect up to 4 a minute for each in the statistics of the server. If there is no answer within
  10 seconds, its subscribers end with `BroadcastDisconnected`.
- With Redis, a `publish()` whose open connection breaks before Redis answers sends the message
  again on a new one. A subscriber can then get it twice, so make handling a message twice
  harmless.
- With Kafka, `subscribe()` returns once the topic is assigned. It fails after 40 seconds for a
  topic that does not exist and cannot be created, so create the topic first. A channel that is
  not a valid topic name raises `ValueError`.

## M06 · Pulsar subscriptions

Every `Broadcast` now receives all messages of the channels it subscribes to. In 0.2.7 they
shared one Pulsar subscription for each channel, and each message reached only one of them. Check
that your application does not rely on that to handle a message once. While both versions run,
every `Broadcast` on the new one receives all messages, and those on 0.2.7 go on sharing them.

A subscriber receives what is published after its `subscribe()` returned, also after a lost
connection. The [README](README.md#pulsar) lists the exceptions. Messages published while nobody
subscribes are no longer kept for the next subscriber.

The subscription of 0.2.7, `broadcast_subscription_<channel>`, stays on the broker. Once the last
process with 0.2.7 is gone, nothing reads it and it keeps every new message. Delete it for each
channel, here for `orders`:

```bash
bin/pulsar-admin topics unsubscribe --subscription broadcast_subscription_orders orders
```

Do not leave it for long. When a topic reaches the backlog quota of the broker, the broker refuses
to publish to it. The default quota is 10 GB for each topic in `standalone.conf`, and none in
`broker.conf`, where the messages fill the disk instead. If you go back to 0.2.7 before you
delete the subscription, its processes receive all the messages that it kept.

## M07 · Type checking

`publish()` now annotates its message as `str`, where 0.2.7 had `Any`. The annotation changes
nothing at runtime, but a type checker reports calls that pass something else. Convert the
message to text first, for example with `json.dumps()`.

## M08 · Custom backends

A subclass of `BroadcastBackend` must implement all of its methods.

- `next_published()` returns `None` when its connection is closed and raises when the backend
  failed.
- `disconnect()` is also called after a `connect()` that failed.
- `unsubscribe()` is also called after a `subscribe()` that failed or was cancelled.

The private attributes `_subscribers` and `_listener_task` of `Broadcast` are gone.

## M09 · Local development

For a checkout, use the Python version in `.python-version` and run `scripts/install`. It reads
`pyproject.toml` and `uv.lock`. Replace local commands that read `requirements.txt` or run
`setup.py` with the commands in [CONTRIBUTING.md](CONTRIBUTING.md).
