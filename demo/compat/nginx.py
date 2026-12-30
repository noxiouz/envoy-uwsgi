"""Replay nginx-tests/uwsgi.t and uwsgi_body.t against Envoy and uWSGI."""

import http.client
import socket

import pytest


def connect():
    return socket.create_connection(("127.0.0.1", 10001), timeout=5)


def request(path="/", *, method="GET", headers=""):
    # Read to EOF. HTTP client libraries hide stray bytes after a HEAD response.
    # The Perl heredocs use LF. Only the chunk framing uses CRLF.
    head = f"{method} {path} HTTP/1.0\nHost: localhost\n{headers}\n"
    with connect() as sock:
        sock.sendall(head.encode())
        raw = b"".join(iter(lambda: sock.recv(16384), b""))
    fields, body = raw.split(b"\r\n\r\n", 1)
    assert int(fields.split()[1]) == 200, raw
    return fields.split(b"\r\n")[1:], body


def test_get_without_length():
    # Both source files issue this request. Only an absent length gives the marker.
    assert request()[1] == b"SEE-THIS"


def test_head():
    fields, body = request("/head", method="HEAD")
    assert b"X-Blah: blah" in fields
    assert body == b""


def test_ignored_headers():
    fields, body = request("/headers", headers="X-Blah: ignored header\n" * 19)
    assert b"X-Blah: blah" in fields
    assert body == b"SEE-THIS"


@pytest.mark.parametrize("target, cluster", [("127.0.0.1:3031", b"python"), ("u", b"u")])
def test_variable_upstream(target, cluster):
    fields, body = request("/var?b=" + target)
    assert b"X-Test-Upstream: " + cluster in fields
    assert not any(field.startswith(b"X-Blah:") for field in fields)
    assert body == b"SEE-THIS"


@pytest.fixture(scope="module")
def repeated_headers():
    headers = "".join(
        f"{name}: {value}\n"
        for name in ["X-Forwarded-For", "Cookie", "Foo"]
        for value in ["foo", "bar", "bazz"]
    )
    return request(headers=headers)[0]


@pytest.mark.parametrize("field", [
    b"X-Forwarded-For: foo, bar, bazz",
    b"X-Cookie: foo; bar; bazz",
    b"X-Foo: foo, bar, bazz",
])
def test_repeated_headers(repeated_headers, field):
    assert field in repeated_headers


@pytest.mark.parametrize("framing, data, expected", [
    # The final LF in the heredoc is outside the declared request body.
    ("Content-Length: 6", b"foobar\n", b"cl=6 'foobar'"),
    ("Content-Length: 0", b"\n", b"cl=0 ''"),
    ("Transfer-Encoding: chunked", b"6\r\nfoobar\r\n0\r\n\r\n", b"cl=6 'foobar'"),
    ("Transfer-Encoding: chunked", b"0\r\n\r\n", b"cl=0 ''"),
])
def test_get_with_body(framing, data, expected):
    head = f"GET / HTTP/1.1\nHost: localhost\nConnection: close\n{framing}\n\n"
    with connect() as sock, http.client.HTTPResponse(sock) as response:
        sock.sendall(head.encode() + data)
        response.begin()
        assert response.status == 200
        assert response.read() == expected
