from http import HTTPStatus

from starlette.testclient import TestClient

from example.app import app


def test_chatroom() -> None:
    with TestClient(app) as client:
        assert client.get("/").status_code == HTTPStatus.OK
        with client.websocket_connect("/") as socket:
            socket.send_text("hello")
            assert socket.receive_text() == "hello"
