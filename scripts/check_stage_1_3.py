"""Exercise the Compose deployment through Nginx and show a queued report."""

import csv
import io
import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
BASE = "http://127.0.0.1:" + os.environ.get("WEB_PORT", "8091")
SERVICES = {"frontend", "api", "worker", "postgres", "redis", "rabbitmq"}


class UnexpectedStatus(AssertionError):
    def __init__(self, method, path, status, expected, body):
        self.status = status
        super().__init__(f"{method} {path}: HTTP {status}, expected {expected}: {body[:300]!r}")


# Проверка ранней версии стенда через Docker Compose. Все команды
# привязаны к каталогу проекта. HTTP-запросы идут на локальный вход,
# который обслуживает Nginx.
def compose(*arguments):
    return subprocess.run(
        ["docker", "compose", *arguments],
        check=True,
        cwd=ROOT,
        timeout=45,
        capture_output=True,
        text=True,
    ).stdout


# Сравниваем ответ с ожидаемым статусом каждого шага. Например,
# HTTP 409 считается успехом проверки, если больше нет свободных мест.
def request(path, method="GET", data=None, expected=200):
    payload = json.dumps(data).encode() if data is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = Request(BASE + path, data=payload, headers=headers, method=method)
    try:
        with urlopen(req, timeout=10) as response:
            status, response_headers, body = response.status, response.headers, response.read()
    except HTTPError as error:
        status, response_headers, body = error.code, error.headers, error.read()
    if status != expected:
        raise UnexpectedStatus(method, path, status, expected, body)
    if body and response_headers.get_content_type() == "application/json":
        return json.loads(body), response_headers
    return body.decode(), response_headers


# Контейнеры и очередь готовы не одновременно. Ожидание ограничено,
# поэтому проверка прерывается с понятным сообщением при сбое.
def wait_for(check, description):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.5)
    raise AssertionError(description)


# Подтверждаем, что контейнеры запущены, сайт открывается, API
# отвечает, а схема PostgreSQL содержит ожидаемые таблицы.
def test_startup():
    for filename in ("docs/architecture.md", "db/001_schema.sql", "docker-compose.yml"):
        assert (ROOT / filename).is_file(), filename
    compose("config", "-q")
    running = set(compose("ps", "--services", "--status", "running").splitlines())
    assert running == SERVICES, running
    assert "События кампуса" in request("/")[0]
    assert request("/app.js")[0]
    assert request("/styles.css")[0]
    assert request("/api/hello")[0] == "hello-world"
    request("/internal/reports/" + str(uuid4()), expected=404)
    assert compose("exec", "-T", "redis", "redis-cli", "PING").strip() == "PONG"
    assert compose(
        "exec", "-T", "postgres", "psql", "-U", "events", "-d", "events", "-Atc",
        "SELECT COUNT(*) FROM pg_tables WHERE schemaname='public' "
        "AND tablename IN ('events', 'registrations', 'report_jobs')",
    ).strip() == "3"
    print("1, 2, 3.2: description, six running services, frontend, hello-world and SQL schema")


# Проверяем отдельно публикацию задачи и её обработку. Во временно
# остановленном worker задача ждёт в RabbitMQ. После восстановления
# результат должен стать готовым CSV с участником.
def test_report(event_path, attendee):
    compose("stop", "worker")
    try:
        report, _ = request(event_path + "/reports", "POST", expected=202)
        path = "/api/reports/" + report["id"]

        def queued():
            if request(path)[0]["state"] != "queued":
                return False
            queues = compose("exec", "-T", "rabbitmq", "rabbitmqctl", "-q", "list_queues",
                             "name", "type", "messages_ready", "consumers")
            for line in queues.splitlines():
                fields = line.split()
                if len(fields) == 4 and fields[:2] == ["event-reports", "quorum"]:
                    return int(fields[2]) >= 1 and fields[3] == "0"
            return False

        wait_for(queued, "No report visible in the quorum queue with worker stopped")
        request(path + "/csv", expected=409)
        print("3.4: published report visible in RabbitMQ while worker is stopped")
    finally:
        compose("start", "worker")

    wait_for(lambda: request(path)[0]["state"] == "ready", "Worker did not finish the CSV")
    ready, _ = request(path)
    assert ready["created_at"] == report["created_at"], ready
    assert datetime.fromisoformat(ready["completed_at"]) >= datetime.fromisoformat(ready["created_at"])
    document, headers = request(path + "/csv")
    rows = list(csv.reader(io.StringIO(document)))
    assert len(rows) == 2 and rows[1][0] == attendee, rows
    assert headers["Content-Disposition"].startswith("attachment;")
    print("3.4: worker consumed the job and returned the expected CSV")


# Используем временное событие, чтобы безопасно проверить SQL-операции,
# Redis и несколько одновременных записей. Очистка сценария удаляет
# только созданные им тестовые данные.
def test_event():
    fields = {
        "title": "Проверка " + str(uuid4()),
        "description": "Автоматический сценарий защиты",
        "capacity": 1,
        "starts_at": "2030-12-01T12:00:00+03:00",
    }
    created, _ = request("/api/events", "POST", fields, expected=201)
    event_id = created["id"]
    path = f"/api/events/{event_id}"

    def catalog():
        events, headers = request("/api/events")
        found = next((event for event in events if event["id"] == event_id), None)
        return found, headers["X-Cache"]

    try:
        event, cache = catalog()
        assert event["title"] == fields["title"] and cache == "MISS"
        assert catalog()[1] == "HIT"
        fields["title"] += " · обновлено"
        request(path, "PUT", fields)
        event, cache = catalog()
        assert event["title"] == fields["title"] and cache == "MISS"
        print("3.1, 3.3: INSERT, SELECT, UPDATE and Redis MISS → HIT → invalidation")

        def book(index):
            data = {"attendee": f"Студент {index}", "request_key": str(uuid4())}
            try:
                result, _ = request(path + "/registrations", "POST", data, expected=201)
                return result, data
            except UnexpectedStatus as error:
                if error.status != 409:
                    raise
                return None

        with ThreadPoolExecutor(max_workers=8) as clients:
            successes = [result for result in clients.map(book, range(8)) if result]
        assert len(successes) == 1, successes
        registration, data = successes[0]
        try:
            repeated, _ = request(path + "/registrations", "POST", data, expected=200)
            assert repeated == registration
            assert catalog()[0]["available"] == 0
            print("Concurrent booking: 1 success, 7 conflicts, same ID on replay")
            test_report(path, data["attendee"])
        finally:
            request(path + "/registrations/" + registration["id"], "DELETE", expected=204)
        assert catalog()[0]["available"] == 1
    finally:
        request(path, "DELETE", expected=204)
    assert catalog()[0] is None
    print("3.1: cancellation frees the seat, DELETE removes the event")


if __name__ == "__main__":
    test_startup()
    test_event()
