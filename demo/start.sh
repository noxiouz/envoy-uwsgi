#!/bin/bash
# Run from the repo root. Each suite binds the same binary uwsgi socket in turn.
set -euo pipefail
export ENVOY_DYNAMIC_MODULES_SEARCH_PATH="${ENVOY_DYNAMIC_MODULES_SEARCH_PATH:-$PWD/target/release}"
envoy --version
gunicorn --version
uwsgi --version
logs=$(mktemp -d)
config=demo/envoy.yaml
if [[ "${1:-}" == --ci ]]; then
  export PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
  config="$logs/envoy.yaml"
  python3 demo/compat/nginx_config.py > "$config"
fi
envoy --disable-hot-restart -c "$config" --concurrency 2 --log-level warning >"$logs/envoy" 2>&1 &
proxy=$!
app=

stop_app() {
  if [[ -n "$app" ]]; then
    kill "$app" 2>/dev/null || true
    wait "$app" 2>/dev/null || true
    app=
  fi
}

cleanup() {
  status=$?
  stop_app
  kill "$proxy" 2>/dev/null || true
  wait "$proxy" 2>/dev/null || true
  if (( status != 0 )); then
    tail -n 30 "$logs"/* >&2
  else
    rm -f "$logs/envoy.yaml" "$logs/envoy" "$logs/gunicorn" "$logs/asgi" "$logs/uwsgi"
    rmdir "$logs"
  fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

python3 demo/check_wire.py

run_gunicorn() {
  local suite=$1
  shift
  gunicorn --config demo/gunicorn_uwsgi.py --protocol uwsgi --bind 127.0.0.1:3031 "$@" >"$logs/$suite" 2>&1 &
  app=$!
  python3 demo/check.py "$suite"
  stop_app
}

run_gunicorn asgi --worker-class asgi --asgi-lifespan off --workers 1 demo.app:asgi
run_gunicorn gunicorn --workers 2 demo.app:application

start_uwsgi() {
  uwsgi --plugin python3 --socket 127.0.0.1:3031 --buffer-size 65535 \
    --master --processes 2 --die-on-term --need-app --wsgi-file "$1" \
    >"$logs/uwsgi" 2>&1 &
  app=$!
}

if [[ "${1:-}" == --ci ]]; then
  bash demo/compat/gunicorn.sh
  start_uwsgi demo/compat/nginx_app.py
  curl -fs --retry 10 --retry-delay 1 --retry-all-errors http://127.0.0.1:10001/ -o /dev/null
  python3 -m pytest -p no:cacheprovider -v demo/compat/nginx.py
  stop_app
fi

start_uwsgi demo/app.py
python3 demo/check.py uwsgi
if [[ "${1:-}" == --serve ]]; then
  echo "Ready at http://127.0.0.1:10000 inside this container"
  wait -n "$app" "$proxy"
fi
