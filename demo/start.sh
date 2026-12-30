#!/bin/bash
# Run from the repo root. Envoy looks for libenvoy_uwsgi.so in this directory.
set -euo pipefail
export ENVOY_DYNAMIC_MODULES_SEARCH_PATH="${ENVOY_DYNAMIC_MODULES_SEARCH_PATH:-$PWD/target/release}"
envoy --version
uwsgi --version
logs=$(mktemp -d)
uwsgi --plugin python3 --socket 127.0.0.1:3031 --buffer-size 65535 \
  --master --processes 2 --die-on-term --need-app --wsgi-file demo/app.py \
  >"$logs/uwsgi" 2>&1 &
app=$!
envoy --disable-hot-restart -c demo/envoy.yaml --concurrency 2 --log-level info >"$logs/envoy" 2>&1 &
proxy=$!

cleanup() {
  status=$?
  kill "$proxy" "$app" 2>/dev/null || true
  wait "$proxy" "$app" 2>/dev/null || true
  if (( status != 0 )); then
    tail -n 30 "$logs/uwsgi" "$logs/envoy" >&2
  fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

python3 demo/check.py
if [[ "${1:-}" == --serve ]]; then
  echo "Ready at http://127.0.0.1:10000 inside this container"
  wait -n "$app" "$proxy"
fi
