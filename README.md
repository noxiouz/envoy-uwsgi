# envoy-uwsgi

A Rust proof of concept for [envoyproxy/envoy#15030](https://github.com/envoyproxy/envoy/issues/15030).
Envoy routes HTTP requests to a cluster that speaks the binary
[uwsgi protocol](https://uwsgi-docs.readthedocs.io/en/latest/Protocol.html) to Python workers.

```text
HTTP/1.1 or h2c → Envoy :10000 → libenvoy_uwsgi.so → uwsgi :3031 → WSGI app
```

The [cluster configuration](demo/envoy.yaml) selects
`envoy.upstreams.http.dynamic_modules`. Envoy manages the TCP connections.
The [module](module/src/lib.rs) translates each request using the
[encoder](protocol/src/request.rs) and [incremental response parser](protocol/src/response.rs).
Both crates forbid unsafe Rust. The Envoy SDK handles native FFI and runs in the Envoy process.

## Run the tests

Run from the repository root. The demo uses a single disposable Linux container.
Both listeners bind to loopback inside the container. No host ports are published.
The source tree is mounted read-only. The build needs network access to Debian,
GitHub and crates.io.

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

[demo/linux.sh](demo/linux.sh) verifies the Envoy binary, builds the module with
the matching SDK, runs the Rust tests and starts Envoy and uWSGI as an unprivileged
user. The [integration suite](demo/check.py) exercises the loaded module with
HTTP/1.1 and h2c, including a binary 1 MiB POST, concurrent keep-alive requests,
HEAD errors and conflicting scheme headers.

### Try a request manually

Use `--serve` to keep the demo running after the tests. Once it prints
`Ready`, run the last two commands in a second terminal.

```sh
container run --rm --name envoy-uwsgi-demo -c 4 -m 4G -v "$PWD:/src:ro" -w /src \
  docker.io/library/rust:1.94-slim-bookworm bash demo/linux.sh --serve

container exec envoy-uwsgi-demo curl -i 'http://127.0.0.1:10000/hello?name=Bob'
container stop envoy-uwsgi-demo
```

### Local Linux development

With Rust, clang, libclang, git, Envoy 1.40.2, Debian uWSGI with its Python 3
plugin, Python 3 and curl with HTTP/2 support installed, run

```sh
cargo test --locked -p uwsgi-protocol
cargo build --locked --release
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
bash demo/start.sh
```

The default module path is `target/release/libenvoy_uwsgi.so`. Set
`ENVOY_DYNAMIC_MODULES_SEARCH_PATH` to the containing directory to use a different build.
Use the same OS, architecture and compatible C library as the Envoy binary.
The demo was exercised on Linux ARM64 with Envoy 1.40.2 and uWSGI 2.0.21.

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
the entire request before invoking the app. The demo keeps buffering off to
preserve request streaming.

## Scope

- Standard WSGI packets only, with both modifiers zero. One upstream connection per
  request. Client keep-alive is independent of upstream connection reuse.
- The WSGI application is mounted at the root. The bridge sets `SERVER_PROTOCOL`
  to HTTP/1.1 for the uWSGI response and omits `REMOTE_ADDR`. It decodes percent
  escapes in `PATH_INFO` and preserves the query string. It skips HTTP headers
  with underscores to avoid ambiguous WSGI names. Envoy's `:scheme` determines
  `REQUEST_SCHEME`, `HTTPS`, and the default port. If present, `X-Forwarded-Proto`
  is normalized to that same scheme before uWSGI derives `wsgi.url_scheme`.
  An explicit port in `:authority` is preserved.
- The variable block is limited to 65,535 bytes. The demo sets the uWSGI buffer
  size to match. Requests with a body require Content-Length and stream in chunks.
  Unknown-length bodies return 411. Request trailers are discarded.
- The response parser accepts HTTP/1.0 and HTTP/1.1 final responses with
  Content-Length or EOF framing. It limits headers to 32 KiB and 100 fields.
  Interim responses and upstream Transfer-Encoding are unsupported.
  Invalid responses return 502 before headers are sent. After that point
  connection termination or timeout must end a failed exchange.
- This is a local experiment. In Envoy 1.40.2 the
  [bridge is alpha and requires trusted peers](https://github.com/envoyproxy/envoy/blob/v1.40.2/source/extensions/extensions_metadata.yaml#L1871-L1875).
  Keep the binary uWSGI socket private and load only trusted libraries.
