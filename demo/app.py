"""Small WSGI and ASGI fixtures. Only run on the local binary uwsgi socket."""

from http import HTTPStatus
import json
import sys
from urllib.parse import parse_qs, quote

if "gunicorn" in sys.modules:
    import gunicorn

    SERVER = ("X-Gunicorn-Version", gunicorn.__version__)
else:
    import uwsgi

    version = uwsgi.version
    SERVER = ("X-Uwsgi-Version", version.decode("ascii") if isinstance(version, bytes) else version)

ERRORS = {f"/error/{code}": HTTPStatus(code) for code in (400, 401, 403, 404, 500, 502, 503)}


async def asgi(scope, receive, send):
    # Gunicorn's async worker has its own binary uwsgi reader.
    body = bytearray()
    if scope["path"] != "/ignore":
        while True:
            event = await receive()
            if event["type"] == "http.disconnect":
                return
            body.extend(event["body"])
            if not event.get("more_body"):
                break
    fields = [(b"x-gunicorn-asgi-version", gunicorn.__version__.encode()),
              (b"x-method", scope["method"].encode()),
              (b"x-path", quote(scope["path"]).encode()),
              (b"x-raw-path", scope["raw_path"]),
              (b"x-query", scope["query_string"]),
              (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": 200, "headers": fields})
    await send({"type": "http.response.body", "body": bytes(body)})


def application(env, start_response):
    path = env["PATH_INFO"]
    headers = [SERVER]
    status = HTTPStatus.OK
    if path in ("/echo", "/form", "/lines"):
        stream = env["wsgi.input"]
        length = env.get("CONTENT_LENGTH")
        headers.append(("X-Request-Length", length if length is not None else "absent"))
        if path == "/lines":
            body = b"".join(iter(stream.readline, b""))
        else:
            body = stream.read(int(length or 0))
        content_type = env.get("CONTENT_TYPE", "application/octet-stream")
        if path == "/form" and content_type == "application/x-www-form-urlencoded":
            body = json.dumps({
                "query": parse_qs(env["QUERY_STRING"]),
                "form": parse_qs(body.decode()),
            }).encode()
            content_type = "application/json"
        headers.append(("Content-Type", content_type))
    elif path in ERRORS:
        status = ERRORS[path]
        headers.append(("Content-Type", "application/json"))
        if status == HTTPStatus.UNAUTHORIZED:
            headers.extend([("WWW-Authenticate", 'Basic realm="one"'),
                            ("WWW-Authenticate", 'Digest realm="two"')])
        body = json.dumps({"code": status}).encode()
    elif path == "/oversized-response":
        # Exceed the bridge's 32 KiB limit to exercise its 502 path.
        headers.append(("X-Pad", "x" * 33000))
        body = b""
    elif path == "/empty":
        start_response("204 No Content", headers)
        return []
    elif path == "/stream":
        start_response("200 OK", headers + [("Content-Type", "text/plain")])
        return [b"first ", b"second"]
    elif path == "/cookies":
        status = HTTPStatus.CREATED
        headers.extend([("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")])
        body = b"created"
    else:
        keys = ("REQUEST_METHOD", "REQUEST_URI", "RAW_URI", "PATH_INFO", "QUERY_STRING",
                "HTTP_HOST", "SERVER_NAME", "SERVER_PORT", "HTTP_X_PROBE",
                "SCRIPT_NAME", "wsgi.url_scheme", "REQUEST_SCHEME", "HTTPS",
                "HTTP_X_FORWARDED_PROTO", "HTTP_COOKIE", "HTTP_X_REPEAT",
                "HTTP_X_FORWARDED_FOR", "HTTP_X_IGNORED", "HTTP_PROXY")
        body = json.dumps({key: env.get(key) for key in keys}).encode()
        headers.append(("Content-Type", "application/json"))
    headers.append(("Content-Length", str(len(body))))
    start_response(f"{status.value} {status.phrase}", headers)
    return [] if env["REQUEST_METHOD"] == "HEAD" else [body]
