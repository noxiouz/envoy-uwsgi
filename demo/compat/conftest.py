"""Replace the Docker fixtures of Gunicorn's uwsgi tests with our live Envoy."""

import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import requests


# The upstream WSGI module imports this decorator and requests these fixtures.
docker_available = pytest.mark.usefixtures("nginx_url")
URL = "http://127.0.0.1:10000"


@contextmanager
def backend(*args):
    root = Path(__file__).parent
    log = root / "gunicorn.log"
    command = [
        sys.executable, "-m", "gunicorn", "--protocol", "uwsgi",
        "--config", str(Path("demo/gunicorn_uwsgi.py").resolve()),
        "--bind", "127.0.0.1:3031", "--graceful-timeout", "1", *args,
    ]
    with log.open("w") as out, subprocess.Popen(
        command, cwd=root, stdout=out, stderr=subprocess.STDOUT
    ) as proc:
        try:
            deadline = time.monotonic() + 10
            reason = "worker exited"
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    reason = requests.get(URL, timeout=2).status_code
                except requests.RequestException as exc:
                    reason = exc
                if reason == 200:
                    yield log
                    return
                time.sleep(0.1)
            pytest.fail(f"Gunicorn not ready ({reason})\n{log.read_text()}")
        finally:
            if proc.poll() is None:
                proc.terminate()


@pytest.fixture(scope="module")
def nginx_url():
    with backend("--workers", "2", "app:application"):
        yield URL


@pytest.fixture
def session():
    with requests.Session() as client:
        client.headers["Connection"] = "keep-alive"
        yield client
