# ruff: noqa: INP001 - runnable example, outside the installed library.
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route, WebSocketRoute
from starlette.templating import Jinja2Templates
from starlette.websockets import WebSocket

from broadcaster import Broadcast

BROADCAST_URL = os.environ.get("BROADCAST_URL", "memory://")

broadcast = Broadcast(BROADCAST_URL)
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


@asynccontextmanager
async def lifespan(_app: Starlette) -> AsyncGenerator[None]:
    """Keep one broker connection open for the lifetime of the application."""
    async with broadcast:
        yield


async def homepage(request: Request) -> Response:
    """Render the chat room."""
    return templates.TemplateResponse(request=request, name="index.html")


async def chatroom_ws(websocket: WebSocket) -> None:
    """Subscribe before accepting the socket so the first message reaches its sender."""
    # Does nothing while connected, and connects again after the broker connection was lost.
    await broadcast.connect()
    async with broadcast.subscribe("chatroom") as subscriber:
        await websocket.accept()
        async with anyio.create_task_group() as group:

            async def send_messages() -> None:
                async for event in subscriber:
                    await websocket.send_text(event.message)
                await websocket.close()
                group.cancel_scope.cancel()

            group.start_soon(send_messages)
            async for message in websocket.iter_text():
                await broadcast.publish(channel="chatroom", message=message)
            group.cancel_scope.cancel()


app = Starlette(
    routes=[Route("/", homepage), WebSocketRoute("/", chatroom_ws, name="chatroom_ws")],
    lifespan=lifespan,
)
