"""End-to-end assertions against Envoy, the Rust .so and a real uWSGI worker."""

import concurrent.futures
import contextlib
import http.client
import json
import socket
import subprocess
import time
import unittest


def connect():
    return http.client.HTTPConnection("127.0.0.1", 10000, timeout=8)


def request(method, path, **kwargs):
    with contextlib.closing(connect()) as conn:
        conn.request(method, path, **kwargs)
        reply = conn.getresponse()
        return reply.status, reply.headers, reply.read()


class BridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # This Envoy release first loads the bridge on the request path.
        deadline = time.monotonic() + 10
        while True:
            try:
                code, headers, body = request("GET", "/hello?name=Bob")
                if code == 200 and headers.get("X-Uwsgi-Version"):
                    print("Real uWSGI response:", body.decode(), flush=True)
                    return
                reason = (code, body[:200])
            except (OSError, http.client.HTTPException) as exc:
                reason = exc
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Stack not ready: {reason}")
            time.sleep(0.1)

    def test_wsgi_environment(self):
        path = "/hello%20world+v2?q=a%2Bb+c&lang=en"
        code, headers, body = request(
            "GET", path, headers={"Host": "example.test:8080", "X-Probe": "ok"}
        )
        self.assertEqual(code, 200)
        self.assertEqual(headers["Server"], "envoy")
        self.assertTrue(headers["X-Uwsgi-Version"])
        self.assertEqual(json.loads(body), {
            "REQUEST_METHOD": "GET", "REQUEST_URI": path, "PATH_INFO": "/hello world+v2",
            "QUERY_STRING": "q=a%2Bb+c&lang=en", "HTTP_HOST": "example.test:8080",
            "SERVER_NAME": "example.test", "SERVER_PORT": "8080", "HTTP_X_PROBE": "ok",
            "SCRIPT_NAME": "", "wsgi.url_scheme": "http", "REQUEST_SCHEME": "http",
            "HTTPS": None, "HTTP_X_FORWARDED_PROTO": "http",
        })

    def test_binary_post(self):
        data = bytes(range(256)) * 4096
        code, headers, body = request(
            "POST", "/echo", body=data, headers={"Content-Type": "application/x-test"}
        )
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "application/x-test")
        self.assertEqual(len(body), len(data))
        self.assertTrue(body == data, "binary round-trip mismatch")

    def test_repeat_headers(self):
        code, headers, body = request("GET", "/cookies")
        self.assertEqual((code, body), (201, b"created"))
        self.assertEqual(headers.get_all("Set-Cookie"), ["a=1", "b=2"])

    def test_head(self):
        code, headers, body = request("HEAD", "/cookies")
        self.assertEqual((code, headers["Content-Length"], body), (201, "7", b""))

    def test_head_errors_preserve_keepalive(self):
        # http.client hides unexpected HEAD response bytes. The next status
        # line must start immediately after the first header block.
        for code, path in [(400, "/bad%xx"), (431, "/" + "a" * 34000),
                           (502, "/oversized-response")]:
            with self.subTest(status=code), socket.create_connection(
                ("127.0.0.1", 10000), timeout=8
            ) as sock, sock.makefile("rb") as stream:
                sock.sendall(f"HEAD {path} HTTP/1.1\r\nHost: example.test\r\n\r\n".encode())
                self.assertTrue(stream.readline().startswith(f"HTTP/1.1 {code} ".encode()))
                http.client.parse_headers(stream)
                sock.sendall(b"GET /cookies HTTP/1.1\r\nHost: example.test\r\n\r\n")
                self.assertEqual(stream.readline(), b"HTTP/1.1 201 Created\r\n")
                http.client.parse_headers(stream)
                self.assertEqual(stream.read(7), b"created")

    def test_no_content(self):
        code, _, body = request("GET", "/empty")
        self.assertEqual((code, body), (204, b""))

    def test_close_delimited_response(self):
        code, headers, body = request("GET", "/stream")
        self.assertEqual((code, body), (200, b"first second"))
        self.assertIsNone(headers["Content-Length"])

    def test_bad_path(self):
        code, _, body = request("GET", "/bad%xx")
        self.assertEqual((code, body), (400, b"invalid path escape"))

    def test_missing_length(self):
        code, _, body = request("POST", "/echo", body=iter([b"abc"]), encode_chunked=True)
        self.assertEqual((code, body), (411, b"Content-Length required"))

    def test_large_environment(self):
        # The path occurs twice in uwsgi vars. Its HTTP representation still fits.
        code, _, body = request("GET", "/" + "a" * 34000)
        self.assertEqual((code, body), (431, b"WSGI headers too large"))

    def test_http2_scheme_overrides_conflicting_forwarded_proto(self):
        # In h2c :scheme remains http even when this header says https.
        response = subprocess.check_output([
            "curl", "--http2-prior-knowledge", "--fail", "-sS", "--max-time", "8",
            "-H", "Host: example.test", "-H", "X-Forwarded-Proto: https",
            "-w", "\\n%{http_version}", "http://127.0.0.1:10000/hello?proto=h2",
        ])
        body, version = response.rsplit(b"\n", 1)
        self.assertEqual(version, b"2")
        env = json.loads(body)
        self.assertEqual(env["QUERY_STRING"], "proto=h2")
        self.assertEqual(env["SERVER_PORT"], "80")
        self.assertIsNone(env["HTTPS"])
        for key in ("wsgi.url_scheme", "REQUEST_SCHEME", "HTTP_X_FORWARDED_PROTO"):
            self.assertEqual(env[key], "http", key)

    def test_concurrent_keepalive(self):
        def worker(i):
            with contextlib.closing(connect()) as conn:
                conn.connect()
                original = conn.sock
                for j in range(8):
                    data = f"worker {i}, request {j}".encode()
                    conn.request("POST", "/echo", body=data)
                    reply = conn.getresponse()
                    self.assertEqual((reply.status, reply.read()), (200, data))
                    self.assertIs(conn.sock, original)

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(8)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
