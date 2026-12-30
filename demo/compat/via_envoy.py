"""Run the same ASGI assertions with an HTTP client in front of the bridge."""

import socket

import pytest

from conftest import backend
from test_asgi_uwsgi_protocol import (
    test_get_is_served,
    test_keepalive_serves_multiple_on_one_worker,
    test_post_body_round_trips,
)


class ViaEnvoy:
    def __init__(self, log):
        self.log = log

    def request(self, variables, body=b""):
        env = dict(variables)
        assert env["SERVER_PROTOCOL"] == "HTTP/1.1"
        assert (env["SERVER_NAME"], env["SERVER_PORT"]) == ("localhost", "80")
        assert int(env["CONTENT_LENGTH"]) == len(body)
        headers = (
            f"{env['REQUEST_METHOD']} {env['REQUEST_URI']} HTTP/1.1\r\n"
            f"Host: localhost\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        )
        with socket.create_connection(("127.0.0.1", 10000), timeout=3) as sock:
            sock.sendall(headers.encode() + body)
            return b"".join(iter(lambda: sock.recv(16384), b""))

    def tracebacks(self):
        return self.log.read_text().count("Traceback")


@pytest.fixture(scope="module")
def server():
    with backend("--worker-class", "asgi", "--workers", "1", "support.uwsgi_asgi_app:app") as log:
        yield ViaEnvoy(log)
