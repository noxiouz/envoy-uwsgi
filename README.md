# envoy-uwsgi

A Rust dynamic module for [Envoy](https://github.com/envoyproxy/envoy/issues/15030)
that lets an HTTP route talk directly to a binary
[uwsgi](https://uwsgi-docs.readthedocs.io/en/latest/Protocol.html) socket.

```text
HTTP client ──HTTP/1.1 or h2c──▶ Envoy + Rust module ──uwsgi──▶ Python server ──▶ app
                                      :10000                       :3031
```

**uwsgi** is the wire protocol. **uWSGI** and **Gunicorn** are two servers
that can read it. The server chooses how to invoke the Python application.

| Python interface | How the application handles HTTP |
| --- | --- |
| [WSGI](https://peps.python.org/pep-3333/) | A synchronous function reads the request from `environ`, calls `start_response` and returns an iterable of body bytes. |
| [ASGI](https://asgi.readthedocs.io/en/latest/specs/main.html) | An async function gets request metadata in `scope`, reads events with `await receive()` and writes the response with `await send(...)`. |

[Gunicorn supports both interfaces over uwsgi](https://gunicorn.org/uwsgi/).
Switching between them leaves the Envoy configuration unchanged. This
proof of concept handles HTTP requests only. WebSocket upgrades and ASGI
lifespan events are outside its scope.

## Quick start

To run the full suite, choose a runtime below. To deploy the module yourself,
see [Connect an existing Envoy on Linux](#connect-an-existing-envoy-on-linux).

Run from the repository root. The demo uses a single disposable Linux container.
Both listeners bind to loopback inside the container. No host ports are published.
The source tree is mounted read-only. The build needs network access to Debian,
GitHub, crates.io and PyPI.

### Apple Container on macOS

```sh
container system start
container run --rm -c 4 -m 4G -v "$PWD:/src:ro" -w /src \
  docker.io/library/rust:1.94-slim-bookworm bash demo/linux.sh
```

### Docker Compose

```sh
docker compose run --rm test
```

[GitHub Actions](.github/workflows/ci.yml) runs the suite on Linux x86-64
for pushes and pull requests to `main`. You can also start it manually from
the Actions tab. To include the same rustfmt and Clippy checks locally, run
`docker compose run --rm -T test --ci`.

### Try a request manually

Use `--serve` to keep Envoy and uWSGI running after the tests. Once it prints
`Ready`, run the last two commands in a second terminal.

```sh
container run --rm --name envoy-uwsgi-demo -c 4 -m 4G -v "$PWD:/src:ro" -w /src \
  docker.io/library/rust:1.94-slim-bookworm bash demo/linux.sh --serve

container exec envoy-uwsgi-demo curl -i 'http://127.0.0.1:10000/hello?name=Bob'
container stop envoy-uwsgi-demo
```

## Connect an existing Envoy on Linux

### 1. Build the module

Use Rust, clang, libclang and git. The [module](module/Cargo.toml) pins the
SDK to Envoy 1.40.2. Build for the same architecture and a compatible C
library as the Envoy process. Run the commands from the repository root.

```sh
cargo build --locked --release -p envoy-uwsgi
```

The result is `target/release/libenvoy_uwsgi.so`. If Envoy runs in a
container, mount the library in that container and use its directory
inside the container for `ENVOY_DYNAMIC_MODULES_SEARCH_PATH`.

### 2. Start one backend

Choose one command for the [sample apps](demo/app.py) and run it in the first
terminal. All three commands bind the same private binary uwsgi socket.
The Gunicorn examples require Python 3.10 or newer.

**uWSGI 2.0.21 with the Debian Python 3 plugin**

```sh
uwsgi --plugin python3 --socket 127.0.0.1:3031 --buffer-size 65535 --master --die-on-term \
  --need-app --wsgi-file demo/app.py
```

**Gunicorn 27.0.1 with a WSGI worker**

```sh
gunicorn --config demo/gunicorn_uwsgi.py --protocol uwsgi --bind 127.0.0.1:3031 \
  demo.app:application
```

**Gunicorn 27.0.1 with an ASGI worker**

The demo disables lifespan because the sample only implements HTTP.

```sh
gunicorn --config demo/gunicorn_uwsgi.py --protocol uwsgi --bind 127.0.0.1:3031 \
  --worker-class asgi --asgi-lifespan off demo.app:asgi
```

Both Gunicorn commands load [compatibility hooks](demo/gunicorn_uwsgi.py).
The bridge decodes `PATH_INFO` once. Gunicorn 27.0.1's
[WSGI worker](https://github.com/benoitc/gunicorn/blob/27.0.1/gunicorn/http/wsgi.py#L280-L289)
would decode it again, turning `/a%252Fb` into `/a/b` instead of `/a%2Fb`.
Its [ASGI worker](https://github.com/benoitc/gunicorn/blob/27.0.1/gunicorn/asgi/protocol.py#L2008-L2016)
passes a Latin-1 string through to the app. The hooks preserve the original
URI and give ASGI the UTF-8 path. uWSGI needs no such configuration.

### 3. Configure Envoy

The [complete example](demo/envoy.yaml) routes `/` to the `python` cluster.
For an existing route, put these fields on its upstream cluster and point
the cluster endpoints at the backend's binary socket. The demo uses
`127.0.0.1:3031` because both processes share a network namespace.

```yaml
typed_extension_protocol_options:
  envoy.extensions.upstreams.http.v3.HttpProtocolOptions:
    "@type": type.googleapis.com/envoy.extensions.upstreams.http.v3.HttpProtocolOptions
    common_http_protocol_options:
      max_requests_per_connection: 1
    explicit_http_config:
      http_protocol_options: {}
upstream_config:
  name: envoy.upstreams.http.dynamic_modules
  typed_config:
    "@type": type.googleapis.com/envoy.extensions.upstreams.http.dynamic_modules.v3.Config
    dynamic_module_config:
      name: envoy_uwsgi
      do_not_close: true
    bridge_name: uwsgi
```

`envoy_uwsgi` selects the shared library and `uwsgi` selects the bridge
it exports. Leave the bridge configuration empty. The cluster uses a
fresh connection per request while clients can keep their HTTP connection
open.

For chunked HTTP/1.1 or HTTP/2 uploads without a length, also copy the
`envoy.filters.http.buffer` filter **before** the router and the two ordered
routes from [demo/envoy.yaml](demo/envoy.yaml). The first route bypasses
buffering when `Content-Length` is present. Otherwise Envoy computes the
length before opening the upstream connection, leaving workers free while
the client uploads. Without the filter the bridge returns 411 if the
request continues past the headers without a length.

If the two processes use separate network namespaces, bind the backend to
a reachable private address and use that address in the cluster. For
Gunicorn, set [`--uwsgi-allow-from`](https://gunicorn.org/uwsgi/#allowed-ips)
to the source IP it sees for Envoy.

### 4. Verify a request

In a second terminal, start Envoy with the example configuration. For
a managed Envoy process, set the same search path in its environment.

```sh
export ENVOY_DYNAMIC_MODULES_SEARCH_PATH="$PWD/target/release"
envoy --disable-hot-restart -c demo/envoy.yaml
```

From a third terminal, send a request to the HTTP listener.

```sh
curl -i --data-binary 'hello' http://127.0.0.1:10000/echo
```

Expect `200 OK` and the body `hello`. The sample sets `X-Uwsgi-Version`
for uWSGI, `X-Gunicorn-Version` for Gunicorn's WSGI worker, and
`X-Gunicorn-Asgi-Version` plus `X-Method: POST` for Gunicorn's ASGI worker.

## How the bridge works

Envoy manages TCP connections. The [module](module/src/lib.rs) sends
a [binary packet](protocol/src/request.rs) containing length-prefixed
variables followed by the request body. The worker returns an HTTP/1.x
response. The [decoder](protocol/src/response.rs) buffers its headers
and streams the body to Envoy. Both Rust crates forbid unsafe code.
The native SDK handles FFI in Envoy's address space.

| Input seen by Envoy | Variables sent to the worker |
| --- | --- |
| `GET /a%20b?x=a%2Bb` | `REQUEST_METHOD=GET`, `REQUEST_URI=/a%20b?x=a%2Bb`, `PATH_INFO=/a b`, `QUERY_STRING=x=a%2Bb` |
| `:authority: example.test:8443` | `HTTP_HOST=example.test:8443`, `SERVER_NAME=example.test`, `SERVER_PORT=8443` |
| `:scheme: https` | `REQUEST_SCHEME=https`, `HTTPS=on`, default port `443` |
| `Content-Type`, `Content-Length` | `CONTENT_TYPE`, `CONTENT_LENGTH` |
| `X-Request-ID` | `HTTP_X_REQUEST_ID` |

## Scope

- Standard WSGI packets only, with both modifiers zero. One upstream connection per
  request. Client keep-alive is independent of upstream connection reuse.
- The app is mounted at the root. The bridge sets `SERVER_PROTOCOL` to
  HTTP/1.1 and omits `REMOTE_ADDR`. It skips header names with underscores
  to avoid ambiguous WSGI names and normalizes any `X-Forwarded-Proto` to
  Envoy's `:scheme` so uWSGI derives the same `wsgi.url_scheme`.
- The variable block is limited to 65,535 bytes, including any computed
  `CONTENT_LENGTH`. The body is separate. Known-length bodies stream directly.
  The demo's Envoy buffer filter accepts up to 1 MiB of body data per
  unknown-length upload and returns 413 for larger bodies. Total memory
  use includes additional buffers and metadata. A headers-only request
  keeps an absent length or an explicit zero. Trailers end the upload
  and are discarded.
- The response parser accepts HTTP/1.0 and HTTP/1.1 final responses with
  Content-Length or EOF framing. It limits headers to 32 KiB and 100 fields.
  Interim responses and upstream Transfer-Encoding are unsupported.
  Invalid responses return 502 before headers are sent. After that point
  connection termination or timeout must end a failed exchange.
- This is a local experiment. In Envoy 1.40.2 the
  [bridge is alpha and requires trusted peers](https://github.com/envoyproxy/envoy/blob/v1.40.2/source/extensions/extensions_metadata.yaml#L1871-L1875).
  Keep the binary uWSGI socket private and load only trusted libraries.

## Tests

[demo/linux.sh](demo/linux.sh) verifies the Envoy binary and Gunicorn wheel,
builds the matching Rust module and runs the codec tests. The unprivileged
[integration runner](demo/start.sh) starts Envoy once. Clients talk directly
to Envoy while each backend takes a turn on the same loopback port.

- [Wire tests](demo/check_wire.py) read the binary request and control when
  the worker sends bytes or closes its socket. For example, the test client
  must receive a partial response before the worker cuts the connection.
- [Live tests](demo/check.py) send the same WSGI requests to Gunicorn and uWSGI.
  Readiness requires a 200 response with the expected server version header.
  Gunicorn derives `SERVER_NAME` and `SERVER_PORT` from its listener and omits
  `REQUEST_URI` and `REQUEST_SCHEME` from the WSGI environment. Both servers
  must preserve `HTTP_HOST`.
  Separate ASGI checks use Gunicorn's asynchronous uwsgi reader.

### Compatibility cases

The table lists scenarios adapted from public suites. The demo runs its own
tests directly against Envoy without nginx or Apache.

| Reference | What the demo checks |
| --- | --- |
| [nginx request bodies](https://github.com/nginx/nginx-tests/blob/e58585462434eef96da3348d75956e7e34e0454a/uwsgi_body.t#L89-L125) and [headers](https://github.com/nginx/nginx-tests/blob/e58585462434eef96da3348d75956e7e34e0454a/uwsgi.t#L95-L125) | Missing and zero lengths, GET with a body, empty and nonempty chunked uploads, repeated cookies and headers |
| [Apache httpd](https://github.com/apache/httpd/blob/87ff7ef0d4e5b22741f7a8c29374aec3323555db/test/modules/proxy/test_15_cgilike_cl.py#L623-L694) and [connection reuse](https://github.com/apache/httpd/blob/87ff7ef0d4e5b22741f7a8c29374aec3323555db/test/modules/proxy/test_15_cgilike_cl.py#L872-L910) | Invalid and repeated lengths, short responses, HEAD and 304 followed by another request on the same client socket |
| [Gunicorn WSGI](https://github.com/benoitc/gunicorn/blob/27.0.1/tests/docker/uwsgi/test_uwsgi_integration.py) and [ASGI](https://github.com/benoitc/gunicorn/blob/27.0.1/tests/test_asgi_uwsgi_protocol.py) | Application errors including 502 with JSON, mixed and concurrent requests, binary uploads and async body reads |
| [uWSGI](https://github.com/unbit/uwsgi/blob/4a49023cba8f9f3d1361e53376d4b5265a082f11/t/core/readline/client.py) and [go-uwsgi](https://github.com/mattn/go-uwsgi/blob/a9a6bec67815cd3cbe6b3ee6914615a434ac22fa/uwsgi_test.go#L25-L102) | Reading to EOF without a final newline and decoding form fields |
| [libtasks](https://github.com/adtechlabs/libtasks/blob/9bb2a8ec7c17cbdfef30e04e7114807be135df10/tests/test_uwsgi_thrift_async.cpp#L94-L152) | The client disconnects before a delayed backend reply |
| [Protocol::UWSGI](https://github.com/team-at-cpan/Protocol-UWSGI/blob/36f0d5e3344a164d9d9c04f526bf1c4fafa63b36/t/build.t) | [Byte-level fixture](protocol/tests/interop.rs) using the Perl test's approach with WSGI modifiers (0, 0). The Perl fixture uses PSGI (5, 0). |

Additional local cases include incomplete response headers, a successful GET
after cancellation, an unread ASGI body, an 8 MiB binary round trip and
separate decoding of form and query parameters.

### Local Linux development

Install Rust with rustfmt and Clippy, clang, libclang, git, Envoy 1.40.2,
Debian uWSGI with its Python 3 plugin, Python 3.10+, Gunicorn 27.0.1 and
curl with HTTP/2 support. Run from the repository root.

```sh
cargo test --locked -p uwsgi-protocol
cargo build --locked --release
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
bash demo/start.sh
```

The demo was exercised on Linux ARM64 with Envoy 1.40.2, Gunicorn 27.0.1 and uWSGI 2.0.21.

## Diagnose an early response without a length

In Envoy 1.40.2, a server that finishes an EOF-delimited response before the
client finishes sending the request can cause a downstream reset. To isolate
this behavior, the optional [diagnostic](demo/early_eof.py) runs Envoy's own
[unmodified test bridge](https://github.com/envoyproxy/envoy/blob/v1.40.2/test/extensions/dynamic_modules/test_data/rust/upstream_http_tcp_bridge.rs)
and a loopback TCP server. It loads no project module and starts no uWSGI worker.

```sh
container run --rm -c 4 -m 4G -v "$PWD:/src:ro" -w /src \
  docker.io/library/rust:1.94-slim-bookworm bash demo/linux.sh --early-eof
```

The server sends the same 12 bytes and half-closes its socket in both cases.
Only the amount uploaded by the client changes. Observed on 1.40.2

```text
FIN after upload (8/8): complete
FIN during upload (4/8): incomplete (missing final chunk)
```

[Envoy enables half-close](https://github.com/envoyproxy/envoy/blob/v1.40.2/source/extensions/upstreams/http/dynamic_modules/upstream_request.cc#L283-L297)
only on the final upstream write. Until then, [the TCP connection converts a FIN
into a close](https://github.com/envoyproxy/envoy/blob/v1.40.2/source/common/network/connection_impl.cc#L815-L838).
The bridge sees the bytes without an EOF callback and [resets the unfinished
response](https://github.com/envoyproxy/envoy/blob/v1.40.2/source/extensions/upstreams/http/dynamic_modules/upstream_request.cc#L245-L250).
Sending an early end marker from the module would truncate the upload.

An accurate response Content-Length lets the module finish without waiting for
EOF. With uWSGI 2.0.21, `--post-buffering 8192` also avoids the reset by reading
the entire request before invoking the app. The demo leaves uWSGI post-buffering off.
