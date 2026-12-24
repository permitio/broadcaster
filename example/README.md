# WebSocket chat

Run this Starlette app locally to see two browsers exchange messages through one
Broadcaster channel. The demo has no authentication or message history. Keep it on
the loopback interface.

## Run without a broker

From the repository root, use [uv](https://docs.astral.sh/uv/) and the Python version
in `.python-version`.

```bash
scripts/install
uv run --locked --all-extras uvicorn example.app:app
```

1. Open [the chat room](http://127.0.0.1:8000/) in two tabs.
2. Join as Alex in one and Mara in the other.
3. Send `hello` from Alex. Both tabs should show `Alex: hello`.
4. Send `/me waves` from Mara. Both tabs should show `Mara waves`.

Stop Uvicorn with Ctrl+C. If a tab disconnects, reload it to rejoin.

## Share a channel across workers

The default `memory://` backend lives inside one process. With Docker Compose available,
start a local Redis instance, then run two workers against it.

```bash
export COMPOSE_PROJECT_NAME=broadcaster-chat
scripts/start redis
BROADCAST_URL=redis://localhost:6379 \
  uv run --locked --all-extras uvicorn example.app:app --workers 2
```

Repeat the two-tab test. After stopping Uvicorn, run `docker compose down` in the same
shell to stop the demo broker. To use a different service, set `BROADCAST_URL` to its
[backend URL](../README.md#choose-a-backend) before starting Uvicorn. For PostgreSQL from
Docker Compose that is `postgres://postgres:postgres@localhost:5432/broadcaster`. With Pulsar,
run one worker, because [each message reaches only one](../README.md#pulsar).

## How it works

[The app](app.py) opens one `Broadcast` connection per worker during startup. For each
WebSocket, it subscribes to `chatroom` before accepting the connection. One task forwards
events to the browser while another publishes incoming messages. Closing the socket
ends the subscription. When the broker connection is lost, the app closes the sockets, and
the next one that joins calls `connect()` again.

[The browser client](templates/index.html) sends JSON and renders names and messages as
plain text. The chat is inspired by [Pieter Noordhuis's PUB/SUB demo][original].

[original]: https://gist.github.com/pietern/348262
