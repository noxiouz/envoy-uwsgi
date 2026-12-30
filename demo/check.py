"""End-to-end assertions against Envoy, the Rust .so and real uwsgi protocol workers."""

import concurrent.futures
import contextlib
import http.client
import json
import socket
import subprocess
import sys
import time
import unittest
from urllib.parse import unquote


BACKEND = "uwsgi"
BACKENDS = {
    "uwsgi": ("uWSGI", "X-Uwsgi-Version"),
    "gunicorn": ("Gunicorn (WSGI)", "X-Gunicorn-Version"),
    "asgi": ("Gunicorn (ASGI)", "X-Gunicorn-Asgi-Version"),
}


def connect():
    return http.client.HTTPConnection("127.0.0.1", 10000, timeout=8)


def request(method, path, **kwargs):
    with contextlib.closing(connect()) as conn:
        conn.request(method, path, **kwargs)
        reply = conn.getresponse()
        return reply.status, reply.headers, reply.read()


class BackendTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # This Envoy release first loads the bridge on the request path.
        label, cls.version_header = BACKENDS[BACKEND]
        deadline = time.monotonic() + 10
        while True:
            try:
                code, headers, body = request("GET", "/hello?name=Bob")
                version = headers.get(cls.version_header)
                if code == 200 and version:
                    print(f"Connected to {label} {version} via Envoy", flush=True)
                    return
                reason = (code, body[:200])
            except (OSError, http.client.HTTPException) as exc:
                reason = exc
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Stack not ready: {reason}")
            time.sleep(0.1)

    def test_percent_encoded_paths(self):
        for path, expected in [("/a%2Fb", "/a/b"), ("/a%252Fb", "/a%2Fb"), ("/caf%C3%A9", "/café")]:
            with self.subTest(path=path):
                code, headers, body = request("GET", path)
                self.assertEqual(code, 200)
                if BACKEND == "asgi":
                    self.assertEqual(headers["X-Raw-Path"], path)
                    value = unquote(headers["X-Path"])
                else:
                    # PEP 3333 represents the path bytes as a Latin-1 string.
                    env = json.loads(body)
                    self.assertEqual(env["RAW_URI" if BACKEND == "gunicorn" else "REQUEST_URI"], path)
                    value = env["PATH_INFO"].encode("latin-1").decode("utf-8")
                self.assertEqual(value, expected)


class AsgiTests(BackendTests):
    def test_async_requests_on_one_worker(self):
        with contextlib.closing(connect()) as conn:
            conn.connect()
            original = conn.sock
            for i in range(5):
                conn.request("GET", f"/hello?i={i}")
                reply = conn.getresponse()
                self.assertEqual((reply.status, reply.read()), (200, b""))
                self.assertEqual(reply.headers["X-Method"], "GET")
                self.assertEqual(reply.headers["X-Path"], "/hello")
                self.assertEqual(reply.headers["X-Query"], f"i={i}")
                self.assertIs(conn.sock, original)

    def test_unread_body_then_binary_upload(self):
        data = bytes(range(256)) * 500
        with contextlib.closing(connect()) as conn:
            conn.connect()
            original = conn.sock
            for path, payload, result in [("/ignore", b"ignored", b""), ("/echo", data, data)]:
                conn.request("POST", path, body=payload)
                reply = conn.getresponse()
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.headers["X-Method"], "POST")
                self.assertTrue(reply.read() == result, path)
                self.assertIs(conn.sock, original)


class BridgeTests(BackendTests):
    def test_wsgi_environment(self):
        path = "/hello%20world+v2?q=a%2Bb+c&lang=en"
        code, headers, body = request(
            "GET", path, headers={"Host": "example.test:8080", "X-Probe": "ok"}
        )
        self.assertEqual(code, 200)
        self.assertEqual(headers["Server"], "envoy")
        self.assertTrue(headers[self.version_header])
        expected = {
            "REQUEST_METHOD": "GET", "REQUEST_URI": path, "RAW_URI": None, "PATH_INFO": "/hello world+v2",
            "QUERY_STRING": "q=a%2Bb+c&lang=en", "HTTP_HOST": "example.test:8080",
            "SERVER_NAME": "example.test", "SERVER_PORT": "8080", "HTTP_X_PROBE": "ok",
            "SCRIPT_NAME": "", "wsgi.url_scheme": "http", "REQUEST_SCHEME": "http",
            "HTTPS": None, "HTTP_X_FORWARDED_PROTO": "http",
            "HTTP_COOKIE": None, "HTTP_X_REPEAT": None,
            "HTTP_X_FORWARDED_FOR": None, "HTTP_X_IGNORED": None, "HTTP_PROXY": None,
        }
        if BACKEND == "gunicorn":
            # Gunicorn builds SERVER_* from the listener and omits these CGI extensions.
            expected.update(SERVER_NAME="127.0.0.1", SERVER_PORT="3031",
                            REQUEST_URI=None, RAW_URI=path, REQUEST_SCHEME=None)
        self.assertEqual(json.loads(body), expected)

    def test_request_headers(self):
        with contextlib.closing(connect()) as conn:
            conn.putrequest("GET", "/hello")
            conn.putheader("X-Repeat", "")
            for value in ("a", "b", "c"):
                conn.putheader("Cookie", f"{value}=1")
                conn.putheader("X-Repeat", value)
            for i in range(1, 4):
                conn.putheader("X-Forwarded-For", f"192.0.2.{i}")
            # Match the many ignored fields in nginx's uwsgi.t.
            for _ in range(20):
                conn.putheader("X_Ignored", "skip")
            conn.putheader("Proxy", "skip")
            conn.putheader("X-Probe", "v" * 4096)
            conn.endheaders()
            reply = conn.getresponse()
            self.assertEqual(reply.status, 200)
            env = json.load(reply)
        self.assertEqual(env["HTTP_COOKIE"], "a=1; b=1; c=1")
        self.assertEqual(env["HTTP_X_REPEAT"], ", a, b, c")
        self.assertEqual(env["HTTP_X_PROBE"], "v" * 4096)
        forwarded = [ip.strip() for ip in env["HTTP_X_FORWARDED_FOR"].split(",")]
        self.assertEqual(forwarded, ["192.0.2.1", "192.0.2.2", "192.0.2.3"])
        self.assertIsNone(env["HTTP_X_IGNORED"])
        self.assertIsNone(env["HTTP_PROXY"])

    def test_application_errors(self):
        for status in (400, 401, 403, 404, 500, 502, 503):
            with self.subTest(status=status):
                code, headers, body = request("GET", f"/error/{status}")
                self.assertEqual(code, status)
                self.assertEqual(headers["Content-Type"], "application/json")
                self.assertEqual(json.loads(body), {"code": status})
                if status == 401:
                    self.assertEqual(headers.get_all("WWW-Authenticate"),
                                     ['Basic realm="one"', 'Digest realm="two"'])

    def test_form_and_query(self):
        code, _, body = request(
            "POST", "/form?q=a%2Bb+c", body=b"q=d+e%2Bf&q=two",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {"query": {"q": ["a+b c"]},
                                           "form": {"q": ["d e+f", "two"]}})

    def test_readline_until_eof(self):
        data = b"".join(f"{i:04d}\n".encode() for i in range(1001)) + b"final"
        code, _, body = request("POST", "/lines", body=data)
        self.assertEqual((code, body), (200, data))

    def test_binary_post(self):
        # Known-length uploads can exceed the 1 MiB buffer for unknown lengths.
        data = bytes(range(256)) * 32768  # 8 MiB
        code, headers, body = request(
            "POST", "/echo", body=data, headers={"Content-Type": "application/x-test"}
        )
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "application/x-test")
        self.assertEqual(headers["Content-Length"], str(len(data)))
        self.assertTrue(body == data, "binary round-trip mismatch")

    def test_repeat_headers(self):
        code, headers, body = request("GET", "/cookies")
        self.assertEqual((code, body), (201, b"created"))
        self.assertEqual(headers.get_all("Set-Cookie"), ["a=1", "b=2"])

    def test_head_preserves_keepalive(self):
        # http.client hides unexpected HEAD response bytes. The next status
        # line must start immediately after the first header block.
        for code, path in [(201, "/cookies"), (400, "/bad%xx"),
                           (431, "/" + "a" * 34000), (502, "/oversized-response")]:
            with self.subTest(status=code), socket.create_connection(
                ("127.0.0.1", 10000), timeout=8
            ) as sock, sock.makefile("rb") as stream:
                sock.sendall(f"HEAD {path} HTTP/1.1\r\nHost: example.test\r\n\r\n".encode())
                line = stream.readline()
                self.assertTrue(line.startswith(f"HTTP/1.1 {code} ".encode()), line)
                headers = http.client.parse_headers(stream)
                if code == 201:
                    self.assertEqual(headers["Content-Length"], "7")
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

    def test_get_body_lengths(self):
        for data, length in [(None, "absent"), (b"", "0"), (b"abcdef", "6")]:
            with self.subTest(length=length):
                code, headers, body = request("GET", "/echo", body=data)
                self.assertEqual((code, body), (200, data or b""))
                self.assertEqual(headers["X-Request-Length"], length)

    def test_chunked_upload(self):
        for method, chunks in [("GET", []), ("GET", [b"abc", b"def"]),
                               ("POST", []), ("POST", [b"a" * 524288, b"b" * 524288])]:
            data = b"".join(chunks)
            with self.subTest(method=method, length=len(data)):
                code, headers, body = request(method, "/echo", body=iter(chunks), encode_chunked=True)
                self.assertEqual(code, 200)
                self.assertEqual(headers["X-Request-Length"], str(len(data)))
                self.assertTrue(body == data, "chunked upload mismatch")

    def test_chunked_with_trailers(self):
        with socket.create_connection(("127.0.0.1", 10000), timeout=8) as sock:
            sock.sendall(b"POST /echo HTTP/1.1\r\nHost: example.test\r\n"
                         b"Transfer-Encoding: chunked\r\nTrailer: X-Note\r\n\r\n"
                         b"3\r\nabc\r\n2\r\nde\r\n0\r\nX-Note: done\r\n\r\n")
            with http.client.HTTPResponse(sock) as reply:
                reply.begin()
                self.assertEqual((reply.status, reply.read()), (200, b"abcde"))
                self.assertEqual(reply.headers["X-Request-Length"], "5")

    def http2(self, path, *args, data=None):
        result = subprocess.check_output([
            "curl", "--http2-prior-knowledge", "--fail", "-sS", "--max-time", "8",
            *args, "-w", "\\n%{http_version}", f"http://127.0.0.1:10000{path}",
        ], input=data)
        body, version = result.rsplit(b"\n", 1)
        self.assertEqual(version, b"2")
        return body

    def test_http2_upload_without_length(self):
        data = bytes(range(256)) * 100
        # Streaming stdin avoids curl adding Content-Length.
        body = self.http2("/echo", "-X", "POST", "-T", "-", "-H", "Content-Length:",
                          "-H", "Expect:", data=data)
        self.assertTrue(body == data, "HTTP/2 upload mismatch")

    def test_large_environment(self):
        # The path occurs twice in uwsgi vars. Its HTTP representation still fits.
        code, _, body = request("GET", "/" + "a" * 34000)
        self.assertEqual((code, body), (431, b"WSGI headers too large"))

    def test_http2_scheme_overrides_conflicting_forwarded_proto(self):
        # In h2c :scheme remains http even when this header says https.
        body = self.http2("/hello?proto=h2", "-H", "Host: example.test",
                          "-H", "X-Forwarded-Proto: https")
        env = json.loads(body)
        self.assertEqual(env["QUERY_STRING"], "proto=h2")
        self.assertEqual(env["SERVER_PORT"], "3031" if BACKEND == "gunicorn" else "80")
        self.assertIsNone(env["HTTPS"])
        self.assertEqual(env["REQUEST_SCHEME"], None if BACKEND == "gunicorn" else "http")
        for key in ("wsgi.url_scheme", "HTTP_X_FORWARDED_PROTO"):
            self.assertEqual(env[key], "http", key)

    def test_mixed_keepalive(self):
        payload = json.dumps({"nested": [42, True]}).encode()
        with contextlib.closing(connect()) as conn:
            conn.connect()
            original = conn.sock
            for method, data in [("GET", None), ("POST", b""), ("GET", None), ("POST", payload)]:
                headers = {"Content-Type": "application/json"} if data else {}
                conn.request(method, "/echo", body=data, headers=headers)
                reply = conn.getresponse()
                self.assertEqual((reply.status, reply.read()), (200, data or b""))
                if data:
                    self.assertEqual(reply.headers["Content-Type"], "application/json")
                self.assertIs(conn.sock, original)

    def test_concurrent_keepalive(self):
        def worker(i):
            with contextlib.closing(connect()) as conn:
                conn.connect()
                original = conn.sock
                for j in range(8):
                    data = f"worker {i}, request {j}".encode()
                    if j == 0:
                        data += bytes([i]) * (1 << 20)
                    conn.request("POST", "/echo", body=data)
                    reply = conn.getresponse()
                    self.assertEqual(reply.status, 200)
                    self.assertTrue(reply.read() == data, f"worker {i}, request {j}")
                    self.assertIs(conn.sock, original)

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(8)))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in BACKENDS:
        BACKEND = sys.argv.pop(1)
    unittest.main(defaultTest="AsgiTests" if BACKEND == "asgi" else "BridgeTests", verbosity=2)
