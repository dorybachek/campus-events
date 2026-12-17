"""Verify Prometheus targets, application metrics and the provisioned Grafana dashboard."""

import base64
import csv
import io
import json
import ssl
from datetime import datetime, timezone
from http.cookiejar import CookieJar
from pathlib import Path
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, HTTPCookieProcessor, Request, build_opener, urlopen
from uuid import uuid4

from lab_forward import forward

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://127.0.0.1:8092"
# Ожидаемые группы Prometheus и число их endpoints на итоговом одноузловом
# стенде. Наличие группы само по себе недостаточно: сверяем число
# целей, готовность каждой и появление рядов метрик.
TARGET_COUNTS = {
    "api": 3,
    "worker": 1,
    "caddy": 1,
    "haproxy": 1,
    "nginx-exporter": 1,
    "postgres": 3,
    "rabbitmq": 3,
    "redis-exporter": 1,
    "node-exporter": 1,
    "kubernetes-apiserver": 1,
    "coredns": 1,
    "manager": 1,
    "operator": 1,
    "cert-manager-controller": 1,
    "cert-manager-cainjector": 1,
    "cert-manager-webhook": 1,
    "prometheus": 1,
    "grafana": 1,
}
INFRASTRUCTURE = {
    "linux_cpu": "count(node_cpu_seconds_total)",
    "linux_memory": "count(node_memory_MemAvailable_bytes)",
    "postgres": "count(cnpg_backends_total)",
    "rabbitmq": "count(rabbitmq_queue_messages_ready)",
    "redis": "redis_up == 1",
    "nginx": "nginx_up == 1",
    "haproxy": 'sum(haproxy_server_status{proxy="api",state="UP"}) == 3',
    "gateway": "count(caddy_http_requests_total)",
    "kubernetes": "count(apiserver_request_total)",
    "dns": "count(coredns_dns_requests_total)",
}
APP_QUERIES = {
    "catalog_requests": 'sum(campus_api_request_duration_seconds_count{route="/api/events",method="GET",status="200"})',
    "registration_requests": 'sum(campus_api_request_duration_seconds_count{route="/api/events/{event_id}/registrations",method="POST",status=~"200|201"})',
    "bookings": "sum(campus_bookings_total)",
    "reports": "sum(campus_reports_completed_total)",
    "worker_acknowledgements": 'sum(campus_worker_report_messages_total{result="acknowledged"})',
}


def json_get(url, headers=None):
    with urlopen(Request(url, headers=headers or {}), timeout=5) as response:
        return json.load(response)


def query(base, expression, headers=None):
    result = json_get(base + "/api/v1/query?" + urlencode({"query": expression}), headers)
    assert result["status"] == "success", result
    return result["data"]["result"]


# Prometheus забирает свежие значения по расписанию. Повторяем запросы
# до следующего успешного сбора, но с ограничением по времени.
def wait_for(check, timeout=45):
    deadline = monotonic() + timeout
    while True:
        try:
            return check()
        except (AssertionError, URLError, TimeoutError):
            if monotonic() >= deadline:
                raise
            sleep(2)


# Проверяем фактическую готовность целей и отличаем недоступный
# endpoint от недостающего exporter или реплики.
def targets(base):
    active = json_get(base + "/api/v1/targets")["data"]["activeTargets"]
    down = {target["scrapeUrl"]: target["lastError"] for target in active if target["health"] != "up"}
    assert not down, down
    counts = {}
    for target in active:
        job = target["labels"]["job"]
        counts[job] = counts.get(job, 0) + 1
    assert counts == TARGET_COUNTS, counts
    return counts


# Снимаем значения прикладных счётчиков до и после тестовых действий.
# Это позволяет подтвердить, что метрика изменилась из-за операции.
def counters(base):
    samples = {name: query(base, expression) for name, expression in APP_QUERIES.items()}
    return {name: float(series[0]["value"][1]) if series else 0 for name, series in samples.items()}


# Создаём отдельное событие, делаем запись с повтором того же ключа
# и заказываем CSV. Результат проверяется через прикладной API
# и связывается с собранными Prometheus метриками.
def exercise_application(wait_until_published):
    context = ssl.create_default_context(cafile=ROOT / ".lab/pki/ca.crt")
    client = build_opener(HTTPSHandler(context=context), HTTPCookieProcessor(CookieJar()))

    def request(path, method="GET", data=None, expected=200):
        headers = {"Origin": ORIGIN}
        if data is not None:
            headers["Content-Type"] = "application/json"
        body = None if data is None else json.dumps(data).encode()
        request = Request(ORIGIN + path, headers=headers, data=body, method=method)
        try:
            response = client.open(request, timeout=8)
        except HTTPError as error:
            if error.code != 429:
                raise
            # Respect the gateway's wait time if the browser used the same IP budget.
            with error:
                delay = int(error.headers.get("Retry-After", "60"))
            sleep(min(61, max(1, delay + 1)))
            response = client.open(request, timeout=8)
        with response:
            assert response.status == expected, (path, response.status, expected)
            return response.read()

    request("/api/events")
    password = (ROOT / ".lab/admin-password").read_text().strip()
    request("/api/session", "POST", {"username": "admin", "password": password})
    marker = uuid4().hex
    event = json.loads(request("/api/events", "POST", {
        "title": "Проверка метрик " + marker[:8], "starts_at": "2035-12-01T12:00:00+03:00", "capacity": 1,
    }, 201))
    path = f'/api/events/{event["id"]}'
    booking = None
    try:
        data = {"attendee": "Monitoring " + marker[:8], "request_key": marker}
        booking = json.loads(request(path + "/registrations", "POST", data, 201))["id"]
        assert json.loads(request(path + "/registrations", "POST", data))["id"] == booking
        report = json.loads(request(path + "/reports", "POST", {}, 202))["id"]
        wait_until_published()

        def check_csv():
            try:
                result = request(f"/api/reports/{report}/csv")
            except HTTPError as error:
                if error.code != 409:
                    raise
                with error:
                    raise AssertionError("CSV is still being generated") from error
            rows = list(csv.reader(io.StringIO(result.decode())))
            assert len(rows) == 2 and rows[1][0] == data["attendee"], rows

        wait_for(check_csv, timeout=20)
    finally:
        if booking is not None:
            request(f"{path}/registrations/{booking}", "DELETE", expected=204)
        request(path, "DELETE", expected=204)
        request("/api/session", "DELETE", expected=204)


# Временные локальные пробросы открывают API Prometheus и Grafana.
# Итоговый JSON содержит цели, метрики до и после и данные дашборда.
def main():
    with forward("prometheus", 9090) as prometheus, forward("grafana", 3000) as grafana:
        counts = wait_for(lambda: targets(prometheus))
        print(f"9.1: {sum(counts.values())} целей Prometheus в состоянии UP", flush=True)
        before = counters(prometheus)
        def published():
            current = query(prometheus, APP_QUERIES["reports"])
            assert current and float(current[0]["value"][1]) > before["reports"], "CSV counter has not changed"

        exercise_application(lambda: wait_for(published))

        def measured_activity():
            after = counters(prometheus)
            increments = {"catalog_requests": 1, "registration_requests": 2, "bookings": 1,
                          "reports": 1, "worker_acknowledgements": 1}
            assert all(after[key] - before[key] >= amount for key, amount in increments.items()), (before, after)
            return after

        after = wait_for(measured_activity)
        print("9.2: запрос каталога, запись с повтором и готовый CSV отражены в метриках", flush=True)
        for name, expression in INFRASTRUCTURE.items():
            assert query(prometheus, expression), (name, expression)

        password = (ROOT / ".lab/grafana-password").read_text().strip()
        credentials = base64.b64encode(f"admin:{password}".encode()).decode()
        headers = {"Authorization": "Basic " + credentials}
        dashboard = json_get(grafana + "/api/dashboards/uid/campus-events", headers)["dashboard"]
        assert len(dashboard["panels"]) == 12
        grafana_source = grafana + "/api/datasources/proxy/uid/campus-prometheus"
        checked_panels = 0
        for panel in dashboard["panels"]:
            for target in panel["targets"]:
                expression = target["expr"].replace("$__rate_interval", "2m")
                assert query(grafana_source, expression, headers), (panel["title"], expression)
            checked_panels += 1
        print(f"9.1–9.2: Grafana читает Prometheus, на дашборде {len(dashboard['panels'])} панелей")
        evidence = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "targets": counts,
            "application_metrics_before": before,
            "application_metrics_after": after,
            "infrastructure": list(INFRASTRUCTURE),
            "grafana_dashboard": dashboard["uid"],
            "grafana_panels_checked": checked_panels,
        }
        (ROOT / ".lab/stage9-results.json").write_text(json.dumps(evidence, indent=2) + "\n")


if __name__ == "__main__":
    main()
