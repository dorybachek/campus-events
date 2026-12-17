"""Check public WAF policy from a separate source on the dedicated Docker network."""

import http.client
import socket
import ssl
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Проба обращается только к HTTPS данного стенда. Проверяем три
# настроенные политики: частоту запросов, разрешённые методы
# и ограничение размера тела. Ожидаемые статусы фиксируем явно.
def run_probe():
    context = ssl.create_default_context(cafile="/ca.crt")

    def send(method="GET", path="/api/hello", body=None, expected=200, chunked=False):
        connection = http.client.HTTPSConnection("127.0.0.1", 8092, timeout=8, context=context)
        connection._create_connection = lambda dest, timeout, source: socket.create_connection(
            ("k3d-university-events-server-0", 30080), timeout,
        )
        headers = {"Content-Type": "application/json"} if body is not None else {}
        try:
            connection.request(method, path, body=body, headers=headers, encode_chunked=chunked)
            response = connection.getresponse()
            response.read()
            accepted = expected if isinstance(expected, tuple) else (expected,)
            if response.status not in accepted:
                raise AssertionError(f"{method} {path}: expected {accepted}, got {response.status}")
            if response.status == 429:
                assert response.getheader("Retry-After")
            return response.status
        finally:
            connection.close()

    def get_ten():
        started = time.monotonic()
        for _ in range(10):
            if send(expected=(200, 429)) == 429:
                return None
        return started

    started = get_ten()
    if started is None:
        print("Waiting for a fresh window on the recycled test IP", flush=True)
        time.sleep(61)
        started = get_ten()
        assert started is not None, "A fresh window did not allow ten requests"
    send(expected=429)
    print("8.1: ten requests returned 200 and the eleventh returned 429", flush=True)
    time.sleep(max(0, 61 - (time.monotonic() - started)))
    send()
    print("8.1: the same IP returned to HTTP 200 after the window", flush=True)

    send("OPTIONS", expected=405)
    send("POST", "/api/events", b" " * 16385, expected=413)
    send("POST", "/api/events", (b" " * 8192, b" " * 8193), expected=413, chunked=True)
    send()
    print("8.2: allowed GET 200, disallowed method 405, oversized request 413 with and without Content-Length")


# После HTTP-проверки сверяем записи Caddy, чтобы убедиться, что
# ответы по методу и размеру связаны с настроенными правилами WAF.
def main():
    if sys.argv[1:] == ["--probe"]:
        run_probe()
        return
    root = Path(__file__).resolve().parents[1]
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    subprocess.run([
        "docker", "run", "--rm", "--network", "k3d-university-events",
        "-v", f"{root / '.lab/pki/ca.crt'}:/ca.crt:ro",
        "-v", f"{Path(__file__).resolve()}:/check.py:ro",
        "python:3.13-slim", "python", "-u", "/check.py", "--probe",
    ], check=True, timeout=175)
    log = subprocess.check_output([
        str(root / "scripts/lab-kubectl.sh"), "-n", "events-edge", "logs", "deployment/gateway",
        "--since-time", started,
    ], cwd=root, text=True, timeout=15)
    assert "Method outside campus application allowlist" in log, "Missing Coraza method decision"
    assert "Request body exceeds 16 KiB" in log, "Missing Coraza size decision"
    print("8.2: both Coraza decisions appeared in the gateway log")


if __name__ == "__main__":
    main()
