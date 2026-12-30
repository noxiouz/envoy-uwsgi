"""Expose what uWSGI received for uwsgi.t and uwsgi_body.t."""


def application(env, start_response):
    headers = [("Content-Type", "text/plain")]
    for name, key in [
        ("X-Forwarded-For", "HTTP_X_FORWARDED_FOR"),
        ("X-Cookie", "HTTP_COOKIE"),
        ("X-Foo", "HTTP_FOO"),
        ("X-Blah", "HTTP_X_BLAH"),
    ]:
        if key in env:
            headers.append((name, env[key]))

    if "CONTENT_LENGTH" in env:
        length = int(env["CONTENT_LENGTH"])
        body = b"cl=%d '%s'" % (length, env["wsgi.input"].read(length))
    else:
        body = b"SEE-THIS"
    # Send the marker even for HEAD so a leaked body is observable.
    start_response("200 OK", headers)
    return [body]
