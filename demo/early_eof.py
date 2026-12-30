"""Isolate Envoy's early upstream FIN handling with its own streaming test module."""

import http.client
from pathlib import Path
import socket
import subprocess
import time


REPLY = b"first second"


def exchange(listener, complete):
    # The client waits for the response without sending the last four bytes
    # in the early case. No sleep or TCP packet boundary controls the outcome.
    with socket.create_connection(("127.0.0.1", 10000), timeout=3) as client:
        data = b"partbody" if complete else b"part"
        client.sendall(b"POST / HTTP/1.1\r\nHost: test\r\nContent-Length: 8\r\n\r\n" + data)
        upstream, _ = listener.accept()
        with upstream, upstream.makefile("rb") as reader:
            upstream.settimeout(3)
            expected = b"METHOD=POST " + data
            assert reader.read(len(expected)) == expected
            upstream.sendall(REPLY)
            # Send a clean FIN while keeping the read half of the connection open.
            upstream.shutdown(socket.SHUT_WR)
            with http.client.HTTPResponse(client) as response:
                response.begin()
                assert response.status == 200 and response.chunked
                assert response.getheader("X-Bridge-Mode") == "dynamic_module"
                try:
                    body = response.read()
                except http.client.IncompleteRead as error:
                    assert error.partial == REPLY
                    return "incomplete (missing final chunk)"
                assert body == REPLY
                return "complete"


def main():
    config = Path("demo/envoy.yaml").read_text()
    config = config.replace("name: envoy_uwsgi", "name: upstream_http_tcp_bridge")
    config = config.replace("bridge_name: uwsgi", "bridge_name: test_bridge")
    with socket.create_server(("127.0.0.1", 3031)) as listener:
        listener.settimeout(3)
        proxy = subprocess.Popen([
            "envoy", "--disable-hot-restart", "--config-yaml", config,
            "--concurrency", "1", "--log-level", "warning",
        ])
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", 10000), timeout=1):
                        break
                except ConnectionRefusedError:
                    if proxy.poll() is not None or time.monotonic() > deadline:
                        raise
                    time.sleep(0.05)

            control = exchange(listener, complete=True)
            print("FIN after upload (8/8):", control)
            assert control == "complete"
            print("FIN during upload (4/8):", exchange(listener, complete=False))
        finally:
            proxy.terminate()
            proxy.wait(timeout=5)


if __name__ == "__main__":
    main()
