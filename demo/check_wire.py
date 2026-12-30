"""Exercise the loaded bridge against a controllable binary uwsgi peer."""

import contextlib
import http.client
import io
import select
import socket
import struct
import time
import unittest


def connect():
    return socket.create_connection(("127.0.0.1", 10000), timeout=4)


class WireTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.listener = socket.create_server(("127.0.0.1", 3031))
        cls.addClassCleanup(cls.listener.close)
        cls.listener.settimeout(4)
        deadline = time.monotonic() + 8
        while True:
            try:
                connect().close()
                return
            except ConnectionRefusedError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    @contextlib.contextmanager
    def upstream(self, client, method="GET", length=None):
        size = "" if length is None else f"Content-Length: {length}\r\n"
        client.sendall(f"{method} /wire HTTP/1.1\r\nHost: example.test\r\n{size}\r\n".encode())
        peer, _ = self.listener.accept()
        peer.settimeout(4)
        with peer, peer.makefile("rb") as request:
            first, n, last = struct.unpack("<BHB", request.read(4))
            self.assertEqual((first, last), (0, 0))
            block = io.BytesIO(request.read(n))

            def field():
                size, = struct.unpack("<H", block.read(2))
                value = block.read(size)
                self.assertEqual(len(value), size)
                return value

            env = {}
            while block.tell() < n:
                key = field()
                self.assertNotIn(key, env)
                env[key] = field()
            self.assertEqual(env[b"REQUEST_METHOD"], method.encode())
            self.assertEqual(env[b"REQUEST_URI"], b"/wire")
            if length is not None:
                self.assertEqual(env[b"CONTENT_LENGTH"], str(length).encode())
            else:
                self.assertEqual(request.read(1), b"")
            yield peer, request

    def headers(self, stream, code):
        line = stream.readline()
        self.assertTrue(line.startswith(f"HTTP/1.1 {code} ".encode()), line)
        return http.client.parse_headers(stream)

    def check_next(self, client, stream):
        with self.upstream(client) as (peer, _):
            peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        self.headers(stream, 200)
        self.assertEqual(stream.read(2), b"ok")

    def test_pending_chunked_upload_leaves_worker_free(self):
        # Wait for Envoy to acknowledge the first request before sending the
        # second. The only upstream connection must belong to the GET.
        with connect() as pending, pending.makefile("rb") as response:
            pending.sendall(b"POST /wire HTTP/1.1\r\nHost: example.test\r\n"
                            b"Expect: 100-continue\r\nTransfer-Encoding: chunked\r\n\r\n")
            self.headers(response, 100)
            pending.sendall(b"1\r\n!\r\n")
            with connect() as client, client.makefile("rb") as stream:
                self.check_next(client, stream)
            # Finish one byte over the limit. Even if the GET arrived first,
            # the rejected POST must never have queued a worker connection.
            pending.sendall(b"100000\r\n" + b"x" * (1 << 20) + b"\r\n0\r\n\r\n")
            self.headers(response, 413)
            self.assertFalse(select.select([self.listener], [], [], 0)[0])

    def test_streaming_post(self):
        with connect() as client, self.upstream(client, "POST", 65536) as (peer, request):
            # The worker must see both the vars and the first bytes before the
            # client finishes sending. The 16-bit packet size excludes the body.
            client.sendall(b"\x00\xff")
            self.assertEqual(request.read(2), b"\x00\xff")
            rest = b"x" * 65534
            client.sendall(rest)
            self.assertEqual(request.read(len(rest) + 1), rest)
            peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
            with client.makefile("rb") as stream:
                self.assertEqual(self.headers(stream, 200)["content-length"], "0")

    def test_invalid_response_before_headers(self):
        for fields, expected in [
            (b"X-Unfinished: ", b"incomplete response headers"),
            (b"Transfer-Encoding: chunked\r\n\r\n", b"unsupported transfer encoding"),
            (b"Content-Length: 5x\r\n\r\n", b"invalid content length"),
            (b"Content-Length: 5\r\nContent-Length: 5\r\n\r\n", b"invalid content length"),
            (b"Content-Length: 5\r\nContent-Length: 6\r\n\r\n", b"invalid content length"),
        ]:
            with self.subTest(fields=fields), connect() as client:
                with self.upstream(client) as (peer, _):
                    peer.sendall(b"HTTP/1.1 200 OK\r\n" + fields)
                with http.client.HTTPResponse(client) as response:
                    response.begin()
                    self.assertEqual((response.status, response.read()), (502, expected))
                with client.makefile("rb") as stream:
                    self.check_next(client, stream)

    def test_short_response_after_headers(self):
        with connect() as client, client.makefile("rb") as stream:
            with self.upstream(client) as (peer, _):
                peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\npart")
                # Only cut the response once the client has seen the partial body.
                self.assertEqual(self.headers(stream, 200)["content-length"], "100")
                self.assertEqual(stream.read(4), b"part")
            # No replacement error page or second status line is legal now.
            with contextlib.suppress(ConnectionResetError):
                self.assertEqual(stream.read(1), b"")

    def test_no_body_preserves_next_status_line(self):
        for method, code, length in [("HEAD", 200, 3), ("HEAD", 200, 6), ("HEAD", 200, 10),
                                     ("GET", 304, 6), ("GET", 204, 6)]:
            with self.subTest(code=code, length=length), connect() as client, client.makefile("rb") as stream:
                with self.upstream(client, method) as (peer, _):
                    peer.sendall(f"HTTP/1.1 {code} Test\r\nContent-Length: {length}\r\n\r\nstray!".encode())
                self.assertEqual(self.headers(stream, code)["content-length"],
                                 None if code == 204 else str(length))
                self.check_next(client, stream)

    def test_streaming_response_with_empty_header(self):
        with connect() as client, client.makefile("rb") as stream:
            with self.upstream(client) as (peer, _):
                peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n"
                             b"X-Empty:\r\nX-Local: hidden\r\nConnection: X-Local\r\n\r\none")
                fields = self.headers(stream, 200)
                self.assertEqual(fields["X-Empty"], "")
                self.assertNotIn("X-Local", fields)
                self.assertEqual(stream.read(3), b"one")
                peer.sendall(b"two")
                self.assertEqual(stream.read(3), b"two")
            self.check_next(client, stream)

    def test_early_response_with_length(self):
        # Do not wait for the client's last four bytes or the worker's FIN.
        with connect() as client, self.upstream(client, "POST", 8) as (peer, request):
            client.sendall(b"part")
            self.assertEqual(request.read(4), b"part")
            peer.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 4\r\n\r\ndeny")
            with http.client.HTTPResponse(client) as response:
                response.begin()
                self.assertEqual((response.status, response.read()), (403, b"deny"))

    def test_cancel_during_upload(self):
        # A complete request would already have caused an upstream half-close.
        # Leave bytes outstanding so EOF here proves the cancellation arrived.
        with connect() as client, self.upstream(client, "POST", 8) as (peer, request):
            client.sendall(b"part")
            self.assertEqual(request.read(4), b"part")
            client.close()
            with contextlib.suppress(ConnectionResetError):
                self.assertEqual(request.read(1), b"")
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nlate")
        with connect() as client, client.makefile("rb") as stream:
            self.check_next(client, stream)


if __name__ == "__main__":
    unittest.main(verbosity=2)
