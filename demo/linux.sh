#!/bin/bash
# Run inside an ephemeral rust:1.94-slim-bookworm container with /src read-only.
set -euo pipefail
cd /src

extra=()
venv_args=()
if [[ "${1:-}" == --ci ]]; then
  extra=(python3-pytest python3-requests python3-yaml)
  venv_args=(--system-site-packages)
fi
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -yqq --no-install-recommends \
  ca-certificates curl git clang libclang-dev python3 python3-venv uwsgi-core uwsgi-plugin-python3 "${extra[@]}" \
  >/tmp/envoy-uwsgi-apt.log

# Digests of the official envoyproxy/envoy v1.40.2 release assets.
case "$(uname -m)" in
  aarch64)
    arch=aarch_64
    sha=b9d6d1e06dd5838a3506de9f4deebad3de9a2ce6cadb87cd76222ca286213baf ;;
  x86_64)
    arch=x86_64
    sha=1d64506e25c1844f146162ddb2ece7010fa4e784faddb40a079021491f1f03cc ;;
  *) echo "Unsupported architecture" >&2; exit 1 ;;
esac
curl -fsSL --retry 3 -o /tmp/envoy \
  "https://github.com/envoyproxy/envoy/releases/download/v1.40.2/envoy-1.40.2-linux-$arch"
echo "$sha  /tmp/envoy" | sha256sum -c -
install -m 0755 /tmp/envoy /usr/local/bin/envoy

export CARGO_TARGET_DIR=/tmp/target
export CARGO_NET_GIT_FETCH_WITH_CLI=true
export ENVOY_DYNAMIC_MODULES_SEARCH_PATH="$CARGO_TARGET_DIR/release"
if [[ "${1:-}" == --early-eof ]]; then
  # This upstream test fixture is shipped in the SDK checkout, without a Cargo target.
  sdk=envoy-proxy-dynamic-modules-rust-sdk
  cargo build --release --locked -p "$sdk"
  host=$(rustc -vV | sed -n 's/^host: //p')
  manifest=$(cargo metadata --offline --locked --format-version 1 --filter-platform "$host" |
    python3 -c 'import json, sys
print(next(p["manifest_path"] for p in json.load(sys.stdin)["packages"] if p["name"] == sys.argv[1]))' "$sdk")
  root=${manifest%/source/extensions/dynamic_modules/sdk/rust/Cargo.toml}
  lib=$ENVOY_DYNAMIC_MODULES_SEARCH_PATH
  rustc --edition 2021 --crate-type cdylib -O -L "dependency=$lib/deps" \
    --extern "envoy_proxy_dynamic_modules_rust_sdk=$lib/libenvoy_proxy_dynamic_modules_rust_sdk.rlib" \
    "$root/test/extensions/dynamic_modules/test_data/rust/upstream_http_tcp_bridge.rs" \
    -o "$lib/libupstream_http_tcp_bridge.so"
  exec setpriv --reuid=nobody --regid=nogroup --clear-groups python3 demo/early_eof.py
fi

if [[ "${1:-}" == --ci ]]; then
  rustup component add rustfmt clippy
  cargo fmt --all -- --check
  cargo clippy --locked --workspace --all-targets -- -D warnings
fi

# Use the same native uwsgi protocol on both application servers.
python3 -m venv "${venv_args[@]}" /tmp/venv
export PATH="/tmp/venv/bin:$PATH"
pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r /dev/stdin <<'REQ'
gunicorn==27.0.1 --hash=sha256:378b26b9a38adcf4592f28828233c1716acc55e833ea06bf48719782efaa0d10
REQ

cargo build --release --locked
cargo test --locked -p uwsgi-protocol
exec setpriv --reuid=nobody --regid=nogroup --clear-groups bash demo/start.sh "$@"
