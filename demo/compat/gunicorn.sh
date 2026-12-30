#!/bin/bash
# Use the tests and apps from the same release as the installed wheel.
set -euo pipefail
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
src=gunicorn-27.0.1
curl -fsSL --retry 3 "https://files.pythonhosted.org/packages/source/g/gunicorn/$src.tar.gz" -o "$work/src.tar.gz"
echo "b1514965361c8b7e8107a80aa2a92636878df1ccfac6dd204a676426e04d9e3e  $work/src.tar.gz" | sha256sum -c -
tar -xzf "$work/src.tar.gz" -C "$work" --strip-components=4 \
  "$src/tests/docker/uwsgi/"{app.py,test_uwsgi_integration.py}
tar -xzf "$work/src.tar.gz" -C "$work" --strip-components=2 \
  "$src/tests/"{test_asgi_uwsgi_protocol.py,support/uwsgi_asgi_app.py}
cp demo/compat/{conftest.py,via_envoy.py} "$work/"
export HOME="$work" GUNICORN_TESTING=1
python3 -m pytest -p no:cacheprovider -v --rootdir="$work" --junitxml="$work/tests.xml" \
  "$work/test_uwsgi_integration.py" "$work/via_envoy.py" "$work/test_asgi_uwsgi_protocol.py"

# A missing import or a skipped Docker marker must not silently reduce coverage.
python3 - "$work/tests.xml" <<'PY'
import sys
from collections import Counter
from xml.etree import ElementTree

cases = ElementTree.parse(sys.argv[1]).iter("testcase")
passed = Counter(c.get("classname").split(".")[0] for c in cases if c.find("skipped") is None)
expected = {"test_uwsgi_integration": 33, "via_envoy": 3, "test_asgi_uwsgi_protocol": 3}
if passed != expected:
    sys.exit(f"Gunicorn test counts: {passed}, expected {expected}")
PY
