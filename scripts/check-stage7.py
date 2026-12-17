"""Exercise role enforcement, the administrative ACL and TLS in the course lab."""

import http.client
import json
import os
import re
import ssl
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
CA = ROOT / ".lab/pki/ca.crt"
ORIGIN = "https://127.0.0.1:8092"
COOKIE = "__Host-events_session"
KUBE = ROOT / "scripts/lab-kubectl.sh"


# Клиент использует локальную CA и сохраняет cookie отдельно для каждой роли.
# Проверки могут открывать публичный HTTPS и временный внутренний вход,
# сохраняя ожидаемый браузерный Origin.
class Client:
    def __init__(self, endpoint=ORIGIN):
        self.endpoint = urlsplit(endpoint)
        self.context = ssl.create_default_context(cafile=CA)
        self.cookie = None

    def request(self, path, *, method="GET", data=None, expected=200, origin=ORIGIN):
        headers = {"Origin": origin}
        if self.cookie is not None:
            headers["Cookie"] = self.cookie
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        if self.endpoint.scheme == "https":
            conn = http.client.HTTPSConnection(
                self.endpoint.hostname, self.endpoint.port, timeout=10, context=self.context,
            )
        else:
            conn = http.client.HTTPConnection(self.endpoint.hostname, self.endpoint.port, timeout=10)
        try:
            conn.request(method, path, body, headers)
            response = conn.getresponse()
            raw = response.read()
            if response.status != expected:
                raise AssertionError(f"{method} {path}: expected {expected}, got {response.status}")
            return {"body": raw, "headers": response.headers}
        finally:
            conn.close()

    # Помимо статуса входа проверяем атрибуты cookie. Сама cookie остаётся
    # в объектах клиента и используется для проверки следующих операций.
    def login(self, username, password):
        result = self.request("/api/session", method="POST", data={"username": username, "password": password})
        header = result["headers"]["Set-Cookie"]
        assert header.startswith(COOKIE + "=")
        assert all(flag in header.lower() for flag in ("secure", "httponly", "samesite=strict", "path=/"))
        self.cookie = header.split(";", 1)[0]
        return json.loads(result["body"])


def kube(*arguments):
    return subprocess.check_output([str(KUBE), *arguments], text=True, cwd=ROOT, timeout=15)


# Отдельная проба проверяет сетевую ACL на входе в тот же учебный стенд.
# Обычная страница остаётся доступна, а административный маршрут
# ограничивается настройкой источника соединения.
def check_other_ip(admin):
    source = """
import http.client, json, socket, ssl, sys
data = json.load(sys.stdin)
context = ssl.create_default_context(cafile="/ca.crt")
conn = http.client.HTTPSConnection("127.0.0.1", 8092, timeout=8, context=context)
conn._create_connection = lambda dest, timeout, source: socket.create_connection(
    ("k3d-university-events-server-0", 30080), timeout
)
for path, expected in (("/api/hello", 200), ("/api/admin/users", 403)):
    conn.request("GET", path, headers={"Cookie": data["cookie"], "X-Forwarded-For": data["gateway"]})
    response = conn.getresponse()
    response.read()
    if response.status != expected:
        raise AssertionError(f"{path}: expected {expected}, got {response.status}")
print("7.2: HTTPS works from another IP, but the admin request returns 403")
"""
    gateway = subprocess.check_output(
        ["docker", "network", "inspect", "k3d-university-events",
         "--format", "{{range .IPAM.Config}}{{.Gateway}}{{end}}"], text=True,
    ).strip()
    subprocess.run(
        ["docker", "run", "--rm", "-i", "--network", "k3d-university-events",
         "-v", f"{CA}:/ca.crt:ro", "python:3.13-slim", "python", "-c", source],
        input=json.dumps({"cookie": admin.cookie, "gateway": gateway}), text=True, check=True, timeout=30,
    )


# Проверяем вход, смену ролей, доступ к своим действиям и ограничения
# на административные операции. Для сценария заводятся временные
# пользователи и событие, которые удаляются при завершении.
def main():
    password = (ROOT / ".lab/admin-password").read_text().strip()
    admin_public = Client()
    upstream = os.environ["EVENTS_LAB_BASE"]
    admin, student, other = Client(upstream), Client(upstream), Client(upstream)
    test_prefix = "check-" + uuid4().hex[:8]
    usernames = [test_prefix, test_prefix + "-other"]
    test_password = uuid4().hex
    events = []
    bookings = []
    data = {"title": "Проверка ролей " + test_prefix, "capacity": 3, "starts_at": "2030-12-01T12:00:00+03:00"}
    admin_public.request("/api/hello")
    clear = http.client.HTTPConnection("127.0.0.1", 8092, timeout=5)
    try:
        clear.request("GET", "/api/hello")
        assert clear.getresponse().status == 400
    finally:
        clear.close()

    student.request("/api/events", method="POST", data=data, expected=401)
    admin.request("/api/session", method="POST", data={"username": "admin", "password": uuid4().hex}, expected=401)
    assert admin_public.login("admin", password)["role"] == "admin"
    admin_public.request("/api/admin/users")
    print("7.2–7.3: TLS verifies against the lab CA, HTTP is rejected, admin IP is allowed")
    check_other_ip(admin_public)
    admin.cookie = admin_public.cookie
    try:
        users = [
            json.loads(admin.request("/api/admin/users", method="POST", data={
                "username": username, "password": test_password, "role": "student",
            }, expected=201)["body"]) for username in usernames
        ]
        assert student.login(usernames[0], test_password)["role"] == "student"
        assert other.login(usernames[1], test_password)["role"] == "student"
        student.request("/api/admin/users", expected=403)
        student.request("/api/events", method="POST", data=data, expected=403)
        admin.request("/api/events", method="POST", data=data, origin="https://example.invalid", expected=403)
        event = json.loads(admin.request("/api/events", method="POST", data=data, expected=201)["body"])["id"]
        events.append(event)
        booking = json.loads(student.request(f"/api/events/{event}/registrations", method="POST", data={
            "attendee": "Проверочный участник", "request_key": str(uuid4()),
        }, expected=201)["body"])["id"]
        booking_path = f"/api/events/{event}/registrations/{booking}"
        bookings.append(booking_path)
        other.request(booking_path, method="DELETE", expected=404)
        student.request(booking_path, method="DELETE", expected=204)
        bookings.remove(booking_path)
        student.request(f"/api/events/{event}/reports", method="POST", expected=403)
        path = "/api/admin/users/" + users[0]["id"] + "/role"
        admin.request(path, method="PUT", data={"role": "organizer"})
        promoted_event = json.loads(student.request("/api/events", method="POST", data=data, expected=201)["body"])["id"]
        events.append(promoted_event)
        admin.request(path, method="PUT", data={"role": "student"})
        student.request(f"/api/events/{promoted_event}", method="DELETE", expected=403)
        student.request("/api/session", method="DELETE", expected=204)
        student.request(f"/api/events/{event}/registrations", method="POST", data={
            "attendee": "Проверочный участник", "request_key": str(uuid4()),
        }, expected=401)
        print("7.1: user creation, role change, ownership and session revocation verified")
    finally:
        for booking_path in bookings:
            admin.request(booking_path, method="DELETE", expected=204)
        for event in events:
            admin.request(f"/api/events/{event}", method="DELETE", expected=204)
        primary = kube("-n", "events-data", "get", "cluster/events-pg", "-o", "jsonpath={.status.currentPrimary}")
        assert all(re.fullmatch(r"check-[0-9a-f]{8}(-other)?", username) for username in usernames)
        kube("-n", "events-data", "exec", primary, "-c", "postgres", "--", "psql", "-Xq", "-d", "events", "-c",
             f"DELETE FROM users WHERE username IN ('{usernames[0]}','{usernames[1]}')")


if __name__ == "__main__":
    if "EVENTS_LAB_BASE" not in os.environ:
        wrapper = ROOT / "scripts/lab-upstream.sh"
        os.execv(wrapper, [str(wrapper), sys.executable, "-u", str(Path(__file__).resolve())])
    main()
