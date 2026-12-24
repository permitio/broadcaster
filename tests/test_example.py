from http import HTTPStatus

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from broadcaster._backends.memory import MemoryBackend
from example.app import app, broadcast


def test_chatroom() -> None:
    with TestClient(app) as client:
        assert client.get("/").status_code == HTTPStatus.OK
        with client.websocket_connect("/") as socket:
            socket.send_text("hello")
            assert socket.receive_text() == "hello"


def test_reload_rejoins_after_the_broker_connection_was_lost() -> None:
    backend = broadcast._backend
    assert isinstance(backend, MemoryBackend)
    with TestClient(app) as client:
        assert client.portal is not None
        with client.websocket_connect("/") as socket:
            # What a backend reports when its connection is lost.
            client.portal.call(backend._published.put, None)
            with pytest.raises(WebSocketDisconnect):
                socket.receive_text()
        with client.websocket_connect("/") as socket:
            socket.send_text("hello again")
            assert socket.receive_text() == "hello again"
