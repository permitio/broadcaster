# Changelog

This history covers the [Permit.io distribution](https://pypi.org/project/permit-broadcaster/).

## 0.3.0 (2026-12-24)

See the [upgrade guide](MIGRATION.md) for what to check before you upgrade.

Thanks for the pull requests behind parts of this version: @kaplanan
([#31](https://github.com/permitio/broadcaster/pull/31)), @lollo89 ([#26](https://github.com/permitio/broadcaster/pull/26)),
@moo-im-a-cow ([#9](https://github.com/permitio/broadcaster/pull/9)), @jshields
([#27](https://github.com/permitio/broadcaster/pull/27)), @david-hamilton-bah
([#6](https://github.com/permitio/broadcaster/pull/6)) and @vchomakov
([#95](https://github.com/permitio/fastapi_websocket_pubsub/pull/95) of fastapi-websocket-pubsub).

- Require Python 3.11 or newer.
- Require aiokafka 0.9.0, asyncpg 0.32.0, pulsar-client 3.9.0 and redis 8.2.0 or newer in the
  extras. The `pulsar` extra no longer installs `anyio`.
- Remove the `test` extra. The test tools are in the `dev` dependency group of a checkout.
- End every subscriber when the backend stops delivering events. A backend failure raises the
  new `BroadcastDisconnected`, a `ConnectionError`. `connect()` can be called again after it.
- Release the backend on every `disconnect()`, also after a failed or cancelled `connect()`,
  and unsubscribe when the body of `subscribe()` raises, or when subscribing fails or is
  cancelled. `disconnect()` ends a `connect()` and a `subscribe()` in progress.
- Connect again after an event loop that closed without a `disconnect()`. Raise a
  `RuntimeError` when a connected `Broadcast` is used from another open event loop.
- Raise `BroadcastDisconnected` from `subscribe()` and `publish()` before `connect()`. Do
  nothing in `connect()` when connected and in `disconnect()` when not connected.
- Raise `BroadcastDisconnected` from a `publish()` that fails after the connection was lost or
  disconnected, with the driver's error as its cause.
- Add `publish_some()`, which sends the first of several messages to a channel in one go and
  returns how many it sent. With a custom backend it sends one message for each call.
- Raise a `ValueError` with a clear message for an invalid broadcast URL and for Kafka TLS files
  that cannot be used. Name the extra to install when a driver is missing.
- Redis: replace `asyncio-redis` with `redis`. End subscribers when their connection is lost
  or the server goes silent, publish on a connection of its own, and accept a username, a
  database number and TLS options in the URL. Raise from `connect()` when Redis cannot be
  reached, instead of trying until it can. Name this library in `CLIENT LIST`.
- PostgreSQL: keep one pool per event loop and open it with 2 connections instead of 10. Run
  one operation at a time on a connection, and wait at most 10 seconds for the server to
  answer it. Let a publish in progress finish on `disconnect()`, and wait at most 10 seconds
  for a connection to be released. Replace idle connections after one is lost. Check a quiet
  connection every 15 seconds, and end subscribers when the server does not answer. End them
  too when the connection closes just as a command starts. Limit how long unacknowledged data
  waits on Linux. Refuse to subscribe to a channel name of more than 63 bytes. Accept a
  SQLAlchemy URL such as `postgresql+psycopg://`, and always connect with asyncpg.
- Kafka: keep the other channels, and their position, when a channel is added or left, also
  during an outage. Return from `subscribe()` once the topic is assigned. Refuse credentials
  in the URL and channels that are not valid topic names.
- Kafka, Pulsar and Redis: skip messages that are not UTF-8 text.
- Pulsar: deliver every message to every `Broadcast` that subscribes to its channel, not to one
  of them, also those published while its connection was lost. End subscribers when a receiver
  fails. Start each connection with an empty queue. Receive each channel in a thread of its
  own, so that many channels do not block the application. Close the reader of a cancelled
  `subscribe()`. Let the process exit when its event loop ended without a `disconnect()`, and
  end a `publish()` that the driver leaves without an answer on `disconnect()`.
- Type subscribers as async iterators of `Event`, and export `Subscriber` and
  `Unsubscribed`.
- Annotate the message of `publish()` as `str`. Only type checkers notice.
- Build with `uv_build` from `pyproject.toml` instead of `setup.py`.

## 0.2.7

- Enable TCP keepalive on PostgreSQL connections to detect silent peers
  ([#28](https://github.com/permitio/broadcaster/pull/28)).
- Fix the publication script's shell compatibility
  ([#29](https://github.com/permitio/broadcaster/pull/29)).

## 0.2.6

- Add Apache Pulsar as an optional backend and include a local broker for development
  ([#20](https://github.com/permitio/broadcaster/pull/20),
  [#21](https://github.com/permitio/broadcaster/pull/21),
  [#22](https://github.com/permitio/broadcaster/pull/22)).

## 0.2.5

- Fix handling of released PostgreSQL connections
  ([#8](https://github.com/permitio/broadcaster/pull/8)).

## 0.2.4

- Pool PostgreSQL connections ([#7](https://github.com/permitio/broadcaster/pull/7)).

## 0.2.3

- Support TLS options for Kafka ([#5](https://github.com/permitio/broadcaster/pull/5)).
- Drop Python 3.7 support.

## 0.2.2

- Support SASL authentication for Kafka ([#2](https://github.com/permitio/broadcaster/pull/2)).
- Include the `py.typed` marker ([#3](https://github.com/permitio/broadcaster/pull/3)).

## 0.2.1

- Publish the Permit.io fork under the `permit-broadcaster` distribution name.
- End subscriptions on PostgreSQL disconnects
  ([#1](https://github.com/permitio/broadcaster/pull/1)).
