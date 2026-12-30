"""Small WSGI fixture. Only run on the local binary uwsgi socket."""

import json

import uwsgi


def application(env, start_response):
    path = env["PATH_INFO"]
    version = uwsgi.version
    if isinstance(version, bytes):
        version = version.decode("ascii")
    headers = [("X-Uwsgi-Version", version)]
    status = "200 OK"
    if path == "/echo":
        body = env["wsgi.input"].read(int(env.get("CONTENT_LENGTH") or 0))
        headers.append(("Content-Type", env.get("CONTENT_TYPE", "application/octet-stream")))
    elif path == "/oversized-response":
        # Exceed the bridge's 32 KiB limit to exercise its 502 path.
        headers.append(("X-Pad", "x" * 33000))
        body = b""
    elif path == "/empty":
        start_response("204 No Content", headers)
        return []
    elif path == "/stream":
        start_response(status, headers + [("Content-Type", "text/plain")])
        return [b"first ", b"second"]
    elif path == "/cookies":
        status = "201 Created"
        headers.extend([("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")])
        body = b"created"
    else:
        keys = ("REQUEST_METHOD", "REQUEST_URI", "PATH_INFO", "QUERY_STRING",
                "HTTP_HOST", "SERVER_NAME", "SERVER_PORT", "HTTP_X_PROBE",
                "SCRIPT_NAME", "wsgi.url_scheme", "REQUEST_SCHEME", "HTTPS",
                "HTTP_X_FORWARDED_PROTO")
        body = json.dumps({key: env.get(key) for key in keys}).encode()
        headers.append(("Content-Type", "application/json"))
    headers.append(("Content-Length", str(len(body))))
    start_response(status, headers)
    return [] if env["REQUEST_METHOD"] == "HEAD" else [body]
