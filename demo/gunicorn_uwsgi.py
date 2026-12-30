"""Adapt the uwsgi PATH_INFO bytes to Gunicorn 27.0.1's HTTP workers."""

from urllib.parse import quote_from_bytes


def pre_request(worker, req):
    if worker.cfg.protocol == "uwsgi" and not hasattr(worker, "asgi"):
        # WSGI unquotes the path again when constructing the environment.
        req.path = quote_from_bytes(req.path.encode("latin-1"))
        req.uri = req.uwsgi_vars.get("REQUEST_URI", req.uri)


def post_worker_init(worker):
    if worker.cfg.protocol != "uwsgi" or not hasattr(worker, "asgi"):
        return

    # The ASGI worker builds its scope before pre_request. The uwsgi
    # parser has read PATH_INFO as Latin-1, while ASGI expects Unicode.
    app = worker.asgi

    async def asgi(scope, receive, send):
        if scope["type"] == "http":
            path = scope["path"].encode("latin-1").decode("utf-8", "replace")
            scope = dict(scope, path=path)
        await app(scope, receive, send)

    worker.asgi = asgi
