# Changelog

This history covers the [Permit.io distribution](https://pypi.org/project/permit-broadcaster/).
For changes on the development branch, see the [upgrade guide](MIGRATION.md).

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
