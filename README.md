# envoy-uwsgi

A Rust dynamic module that lets [Envoy](https://github.com/envoyproxy/envoy/issues/15030)
forward HTTP requests directly to a server speaking the binary
[uwsgi protocol](https://uwsgi-docs.readthedocs.io/en/latest/Protocol.html).

```text
HTTP client ──HTTP/1.1 or h2c──▶ Envoy + Rust module ──uwsgi──▶ uWSGI or Gunicorn
```

Envoy handles HTTP routing and client keep-alive. The module sends a uwsgi
packet followed by the request body and streams the response back to
Envoy. Each request uses a fresh upstream connection.

This proof of concept targets Envoy 1.40.2 and trusted peers. Keep the
binary socket private. WebSocket upgrades are unsupported.

## Install on Linux

From the [GitHub release](https://github.com/noxiouz/envoy-uwsgi/releases)
tested with your Envoy version, download `SHA256SUMS` and the library for your
architecture (`amd64` or `arm64`). The binaries are built on Debian 12 with glibc.
In the download directory, verify the library and give it the name Envoy loads.

```sh
asset=libenvoy_uwsgi-linux-amd64.so  # or libenvoy_uwsgi-linux-arm64.so
grep -F "  $asset" SHA256SUMS | sha256sum --check - &&
  install -m 0644 "$asset" libenvoy_uwsgi.so
```

## Example configuration

Set `ENVOY_DYNAMIC_MODULES_SEARCH_PATH` to the directory containing
`libenvoy_uwsgi.so`. Add this cluster to Envoy and route requests to
`python`. The example assumes the backend listens on `127.0.0.1:3031`
in the same network namespace as Envoy.

```yaml
static_resources:
  clusters:
    - name: python
      type: STATIC
      connect_timeout: 1s
      # A standard uwsgi connection carries exactly one request.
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
      load_assignment:
        cluster_name: python
        endpoints:
          - lb_endpoints:
              - endpoint:
                  address:
                    socket_address: {address: 127.0.0.1, port_value: 3031}
```

Leave the bridge configuration empty. Uploads with `Content-Length` stream
directly. For uploads without a length, place `envoy.filters.http.buffer`
before the router and use the two ordered routes in the
[full configuration](demo/envoy.yaml). Envoy buffers up to 1 MiB before
contacting a worker. Without the filter, these uploads return HTTP 411.

For Gunicorn 27.0.1, use `--protocol uwsgi` with
[`--config demo/gunicorn_uwsgi.py`](demo/gunicorn_uwsgi.py) to preserve
encoded paths. If the backend responds before an upload finishes, send
an accurate `Content-Length` to avoid a [reset in Envoy 1.40.2](DEVELOPMENT.md#diagnose-an-early-response-without-a-length).

See [DEVELOPMENT.md](DEVELOPMENT.md) for build instructions, sample servers,
tests and protocol details.
