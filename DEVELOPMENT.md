# Developing envoy-uwsgi

The [README](README.md) shows how to configure a cluster. To try the module
locally, [run the demo](#run-the-demo) in a container or
[build and run on Linux](#build-and-run-on-linux).

## Run the demo

Run from the repository root. The demo uses a single disposable Linux container.
Both listeners bind to loopback inside the container. No host ports are published.
The source tree is mounted read-only. The build needs network access to Debian,
GitHub, crates.io and PyPI. The CI checks also download rustfmt and Clippy.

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
the Actions tab. Run `docker compose run --rm -T test --ci` locally to include
rustfmt, Clippy and the [compatibility suites](#compatibility-cases).

### Release a Linux module

The [release workflow](.github/workflows/release.yml) runs on version tags
such as `v0.1.0`. Set the version in [module/Cargo.toml](module/Cargo.toml)
and commit the change to `main` before tagging that commit.

```sh
git tag -s v0.1.0 -m "envoy-uwsgi v0.1.0"
git push origin refs/tags/v0.1.0
```

Each native Linux runner runs the full CI suite and extracts the same
`libenvoy_uwsgi.so` that Envoy loaded. After both amd64 and arm64 pass,
the workflow publishes both libraries, `SHA256SUMS`, `LICENSE` and `NOTICE`
in one GitHub release. The release notes identify the Envoy SDK version.
An existing published release is left untouched.

### Try a request with Apple Container

Use `--serve` to keep Envoy and uWSGI running after the tests. Once it prints
`Ready`, run the last two commands in a second terminal.

```sh
container run --rm --name envoy-uwsgi-demo -c 4 -m 4G -v "$PWD:/src:ro" -w /src \
  docker.io/library/rust:1.94-slim-bookworm bash demo/linux.sh --serve

container exec envoy-uwsgi-demo curl -i 'http://127.0.0.1:10000/hello?name=Bob'
container stop envoy-uwsgi-demo
```

## Build and run on Linux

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

### 3. Start Envoy

The [demo configuration](demo/envoy.yaml) routes requests on
`127.0.0.1:10000` to the [cluster in the README](README.md#example-configuration).
The module exports the `uwsgi` bridge and accepts only an empty bridge
configuration. Place `envoy.filters.http.buffer` before `envoy.filters.http.router`
so Envoy computes missing lengths before opening a worker connection.
The first route bypasses buffering when `Content-Length` is present.

If the two processes use separate network namespaces, bind the backend to
a reachable private address and use that address in the cluster. For
Gunicorn, set [`--uwsgi-allow-from`](https://gunicorn.org/uwsgi/#allowed-ips)
to the source IP it sees for Envoy.

In a second terminal, start Envoy with the example configuration. For
a managed Envoy process, set the same search path in its environment.

```sh
export ENVOY_DYNAMIC_MODULES_SEARCH_PATH="$PWD/target/release"
envoy --disable-hot-restart -c demo/envoy.yaml
```

### 4. Verify a request

From a third terminal, send a request to the HTTP listener.

```sh
curl -i --data-binary 'hello' http://127.0.0.1:10000/echo
```

Expect `200 OK` and the body `hello`. The sample sets `X-Uwsgi-Version`
for uWSGI, `X-Gunicorn-Version` for Gunicorn's WSGI worker, and
`X-Gunicorn-Asgi-Version` plus `X-Method: POST` for Gunicorn's ASGI worker.

## Native macOS demo

Use an arm64 build of Envoy 1.40.2 with the upstream dynamic module
extension, Xcode Command Line Tools, Rust and uWSGI with Python built in.
Run from the repository root. The module resolves Envoy callbacks when
loaded. Envoy looks up the library by name with a `.so` suffix on macOS.

```sh
cargo rustc --release --locked -p envoy-uwsgi --lib -- -C link-arg=-Wl,-undefined,dynamic_lookup
cp target/release/libenvoy_uwsgi.dylib target/release/libenvoy_uwsgi.so
uwsgi --socket 127.0.0.1:3031 --buffer-size 65535 --master --die-on-term \
  --need-app --wsgi-file demo/app.py
```

[Start Envoy](#3-start-envoy) in a second terminal. In a third, run
`python3 demo/check.py uwsgi` with an HTTP/2-capable curl on your path.

## How the bridge works

Envoy manages TCP connections. The [module](module/src/lib.rs) sends
a [binary packet](protocol/src/request.rs) containing length-prefixed
variables followed by the request body. The worker returns an HTTP/1.x
response. The [decoder](protocol/src/response.rs) parses complete headers
in place and buffers only headers split across reads. The module passes
borrowed fields to Envoy, which copies them and lowercases their names.
Response bodies are streamed. Both Rust crates forbid unsafe code.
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
  Envoy can combine several `X-Forwarded-For` lines before invoking the
  module. The bridge trims each entry in a list and joins them with `, `.
- The variable block is limited to 65,535 bytes, including any computed
  `CONTENT_LENGTH`. The body is separate. Known-length bodies stream directly.
  The demo's Envoy buffer filter accepts up to 1 MiB of body data per
  unknown-length upload and returns 413 for larger bodies. Total memory
  use includes additional buffers and metadata. A headers-only request
  keeps an absent length or an explicit zero. Trailers end the upload
  and are discarded.
- The response parser accepts HTTP/1.0 and HTTP/1.1 final responses with
  Content-Length or EOF framing. It limits headers to 32 KiB and 100 fields.
  A declared length ends the response even if the final read contains
  extra bytes. The module discards the excess on this single-use upstream
  connection. Interim responses and upstream Transfer-Encoding are unsupported.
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
  Gunicorn's ASGI worker has its own uwsgi reader, so the suite exercises
  both worker types with the same Envoy configuration.

### Compatibility cases

The wire tests cover Apache httpd's response framing cases in the normal
demo run. They check HTTP results and the next response on the same client
connection. They do not reproduce Apache configuration modes or log messages.

CI adds two suites. Neither needs nginx or Apache running.

- [Gunicorn](demo/compat/gunicorn.sh) verifies the SHA-256 of the 27.0.1
  source archive and extracts the original test modules and applications.
  [Fixtures](demo/compat/conftest.py) point the 33 WSGI cases at Envoy.
  The three ASGI cases run twice, through an [HTTP adapter](demo/compat/via_envoy.py)
  in front of Envoy and directly against Gunicorn with the original binary
  client. CI checks the pass count for each group.
- [nginx-tests](demo/compat/nginx.py) covers 13 upstream assertions in 12
  pytest cases against real uWSGI. Both files share the same GET without a length.
  A [CI-only listener](demo/compat/nginx_config.py) on loopback port 10001
  accepts HTTP/1.0 and formats response header names like the fixtures.
  Two fixed values of `?b=` select clusters pointing at the same worker.

| Reference | What the demo checks |
| --- | --- |
| [nginx request bodies](https://github.com/nginx/nginx-tests/blob/e58585462434eef96da3348d75956e7e34e0454a/uwsgi_body.t#L89-L125) and [headers](https://github.com/nginx/nginx-tests/blob/e58585462434eef96da3348d75956e7e34e0454a/uwsgi.t#L95-L125) | HTTP/1.0 GET and HEAD, 19 ignored headers, two upstream choices, repeated headers and cookies, absent, fixed-length and chunked bodies |
| [Apache httpd](https://github.com/apache/httpd/blob/87ff7ef0d4e5b22741f7a8c29374aec3323555db/test/modules/proxy/test_15_cgilike_cl.py#L623-L694) and [connection reuse](https://github.com/apache/httpd/blob/87ff7ef0d4e5b22741f7a8c29374aec3323555db/test/modules/proxy/test_15_cgilike_cl.py#L861-L910) | Exact, zero, excess and short bodies, invalid and repeated lengths, HEAD and 304, connection reuse or termination |
| [Gunicorn WSGI](https://github.com/benoitc/gunicorn/blob/27.0.1/tests/docker/uwsgi/test_uwsgi_integration.py) and [ASGI](https://github.com/benoitc/gunicorn/blob/27.0.1/tests/test_asgi_uwsgi_protocol.py) | Application errors including 502 with JSON, mixed and concurrent requests, binary uploads and async body reads |
| [uWSGI](https://github.com/unbit/uwsgi/blob/4a49023cba8f9f3d1361e53376d4b5265a082f11/t/core/readline/client.py) and [go-uwsgi](https://github.com/mattn/go-uwsgi/blob/a9a6bec67815cd3cbe6b3ee6914615a434ac22fa/uwsgi_test.go#L25-L102) | Reading to EOF without a final newline and decoding form fields |
| [libtasks](https://github.com/adtechlabs/libtasks/blob/9bb2a8ec7c17cbdfef30e04e7114807be135df10/tests/test_uwsgi_thrift_async.cpp#L94-L152) | The client disconnects before a delayed backend reply |
| [Protocol::UWSGI](https://github.com/team-at-cpan/Protocol-UWSGI/blob/36f0d5e3344a164d9d9c04f526bf1c4fafa63b36/t/build.t) | [Byte-level fixture](protocol/tests/interop.rs) using the Perl test's approach with WSGI modifiers (0, 0). The Perl fixture uses PSGI (5, 0). |

Additional local cases include incomplete response headers, a successful GET
after cancellation, an unread ASGI body, an 8 MiB binary round trip and
separate decoding of form and query parameters.

### Run the tests on Linux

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

To include the CI compatibility suites in a native run, install pytest,
requests and PyYAML in the Python environment containing Gunicorn and run
`bash demo/start.sh --ci`. The Gunicorn tests download the source archive
from PyPI at runtime.

The demo was exercised on Linux ARM64 with Envoy 1.40.2, Gunicorn 27.0.1 and uWSGI 2.0.21.

## Benchmark the codec

Run `cargo bench --locked --bench codec` from the repository root.
The [benchmark](protocol/benches/codec.rs) reports median wall time per
operation across nine batches after warmup. It covers request encoding,
whole and fragmented responses, and an encode/decode pair. It uses
`feed_borrowed` like the bridge. The convenience method `feed` returns
owned headers for callers that retain them across reads. The benchmark
excludes Envoy, sockets and Python.

On macOS, profile a separate run under load with
`/usr/bin/sample "$ENVOY_PID" 4 1 -file trace.sample`. Stack samples include
time spent waiting. For sustained loopback tests, watch for temporary port
exhaustion as each uwsgi request opens a new upstream connection.

## TODO

- [ ] When upgrading Envoy, [rerun the early response diagnostic](#diagnose-an-early-response-without-a-length).
  If both responses complete, add a regression test with the project module
  and update the workaround in the [README](README.md#example-configuration).

### Diagnose an early response without a length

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
Only the amount uploaded by the client changes. On Envoy 1.40.2 the response
completes only after the full upload.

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
