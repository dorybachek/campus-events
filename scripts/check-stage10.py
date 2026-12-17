"""Check that logs were indexed and that notifications reached the local inbox."""

import json
import ssl
import subprocess
import sys
from datetime import datetime, timezone
from time import sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen
from uuid import uuid4

from lab_forward import KUBECTL, ROOT, forward
from stage10_admin import basic, json_request, request, until
from stage10_credentials import NAMESPACE, STATE, read_credentials

ORIGIN = "https://127.0.0.1:8092"
# Список прикладных источников, которые должны появиться во всех трёх
# системах журналирования. Служебные компоненты тоже могут присутствовать
# в индексе и не влияют на обязательный набор.
PROJECT_COMPONENTS = {"api", "worker", "postgres", "redis", "rabbitmq", "haproxy", "nginx", "caddy"}


def kubectl(*arguments):
    return subprocess.check_output([str(KUBECTL), *arguments], cwd=ROOT, text=True, timeout=30).strip()


# Запрос на публичный HTTPS-вход доверяет только локальной CA стенда.
# При проверке логов случайное попадание в окно лимита можно переждать.
# При проверке оповещений 429 сам служит ожидаемым результатом.
def campus(path, *, wait_on_limit=False):
    context = ssl.create_default_context(cafile=ROOT / ".lab/pki/ca.crt")
    try:
        with urlopen(ORIGIN + path, context=context, timeout=6) as response:
            return response.status
    except HTTPError as error:
        with error:
            status = error.code
            retry_after = error.headers.get("Retry-After", "60")
    if status == 429 and wait_on_limit:
        delay = int(retry_after) if retry_after.isdecimal() else 60
        sleep(min(61, max(1, delay + 1)))
        return campus(path)
    return status


# Сохраняем воспроизводимое подтверждение проверки в .lab. Отчёт
# фиксирует время UTC и результаты, но не реквизиты поиска.
def save_evidence(name, result):
    path = STATE / f"{name}-results.json"
    record = {"checked_at": datetime.now(timezone.utc).isoformat(), **result}
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    print(f"Результат в {path.relative_to(ROOT)}", flush=True)


# Три адаптера ниже приводят результаты разных API к одному виду:
# имя компонента и количество сообщений. Проверка сравнивает
# одинаковый набор независимо от языка поискового запроса.
def elastic_search(base, headers, marker=None):
    data = {"size": 0, "aggs": {"components": {"terms": {"field": "component", "size": 50}}}}
    if marker:
        data["query"] = {"match": {"message": marker}}
    raw = json_request(base + "/campus-logs-*/_search", headers, method="POST", data=data)
    return {item["key"]: item["doc_count"] for item in raw["aggregations"]["components"]["buckets"]}


def graylog_search(base, headers, marker=None):
    query = f'message:"{marker}"' if marker else "*"
    result = json_request(base + "/api/search/aggregate", {**headers, "Accept": "application/json"},
                          method="POST", data={
                              "query": query,
                              "timerange": {"type": "relative", "range": 604800},
                              "group_by": [{"field": "component"}],
                              "metrics": [{"function": "count"}],
                          })
    return {component: int(count) for component, count in result["datarows"]}


def splunk_search(base, headers, marker=None):
    # This forward terminates at the local pod's management API, which uses its bundled certificate.
    context = ssl._create_unverified_context()
    term = f' "*{marker}*"' if marker else ""
    query = (
        'search index=main sourcetype="campus:json" earliest=-7d' + term
        + " | spath input=_raw path=component output=component | stats count by component"
    )
    data = urlencode({"search": query, "output_mode": "json"}).encode()
    raw = request(base + "/services/search/v2/jobs/export", headers, method="POST", data=data, context=context)
    results = {}
    for line in raw.splitlines():
        row = json.loads(line)
        result = row.get("result")
        if result and "component" in result:
            results[result["component"]] = int(result["count"])
    return results


# Сначала проверяем попадание записей всех источников. Затем сверяем
# один уникальный контрольный запрос в журналах Caddy, HAProxy и API.
# Свежий маркер отделяет текущий запрос от старых сообщений.
def check_logs(profile):
    marker = "campusprobe" + uuid4().hex
    assert campus(f"/api/{marker}", wait_on_limit=True) == 404, "Не получен контрольный ответ API"
    assert campus("/", wait_on_limit=True) == 200, "Не открылась страница каталога"

    credentials = read_credentials()
    if profile == "elk":
        service, port, scheme = "elasticsearch", 9200, "http"
        search = elastic_search
        headers = basic("elastic", credentials["ELASTIC_PASSWORD"])
    elif profile == "graylog":
        service, port, scheme = "graylog", 9000, "http"
        search = graylog_search
        headers = basic("admin", credentials["GRAYLOG_PASSWORD"])
        headers["X-Requested-By"] = "campus-lab"
    else:
        service, port, scheme = "splunk", 8089, "https"
        search = splunk_search
        headers = basic("admin", credentials["SPLUNK_PASSWORD"])

    with forward(service, port, namespace=NAMESPACE, scheme=scheme) as base:
        def components_indexed():
            counts = search(base, headers)
            assert PROJECT_COMPONENTS <= set(counts), f"Ждём журналы {sorted(PROJECT_COMPONENTS - set(counts))}"
            return counts

        def marker_indexed():
            counts = search(base, headers, marker)
            assert {"caddy", "haproxy", "api"} <= set(counts), f"Контрольный запрос пока виден в {sorted(counts)}"
            return counts

        components = until(components_indexed, timeout=300)
        trace = until(marker_indexed, timeout=180)
        print(f"10.1–10.2 {profile}: есть журналы всех 8 компонентов приложения", flush=True)
        print("Один запрос найден в журналах Caddy, HAProxy и API", flush=True)
        save_evidence(profile, {"components": components, "marker": marker, "marker_sources": trace})


# Проверяем доставку до Mailpit. Старые письма запоминаются по ID.
# Потом создаём ожидаемые условия предупреждения и сбоя, ждём
# новые письма и восстанавливаем worker в блоке finally.
def check_alerts():
    with forward("mailpit", 8025, namespace=NAMESPACE) as base, forward("prometheus", 9090) as prom:
        def alerts_clear():
            alerts = json_request(prom + "/api/v1/alerts", {})["data"]["alerts"]
            names = {alert["labels"]["alertname"] for alert in alerts}
            assert names.isdisjoint({"CampusWafRateLimit", "CampusWorkerUnavailable"}), names

        until(alerts_clear, timeout=150)

        def messages():
            return json_request(base + "/api/v1/messages?limit=100", {})["messages"]

        before = {message["ID"] for message in messages()}

        def new_mail(needle):
            for message in messages():
                if message["ID"] not in before and needle in message["Subject"]:
                    return message
            raise AssertionError(f"Ждём письмо {needle}")

        statuses = [campus("/api/hello") for _ in range(11)]
        assert 200 in statuses and 429 in statuses, statuses
        warning = until(lambda: new_mail("FIRING WARNING CampusWafRateLimit"))
        print("10.3: Mailpit получил WARNING после HTTP 429", flush=True)

        replicas = kubectl("-n", "events-app", "get", "deployment/worker", "-o", "jsonpath={.spec.replicas}")
        assert int(replicas) > 0, "Перед проверкой worker должен работать"
        try:
            kubectl("-n", "events-app", "scale", "deployment/worker", "--replicas=0")
            critical = until(lambda: new_mail("FIRING CRITICAL CampusWorkerUnavailable"))
            print("10.3: Mailpit получил CRITICAL при остановке worker", flush=True)
        finally:
            kubectl("-n", "events-app", "scale", "deployment/worker", f"--replicas={replicas}")
            kubectl("-n", "events-app", "rollout", "status", "deployment/worker", "--timeout=25s")
        recovered = until(lambda: new_mail("RESOLVED CRITICAL CampusWorkerUnavailable"))
        print("10.3: worker восстановлен, Mailpit получил RESOLVED", flush=True)

        save_evidence("alerts", {"waf_http_statuses": statuses, "notifications": [
            {"subject": message["Subject"], "id": message["ID"]}
            for message in (warning, critical, recovered)
        ]})


if __name__ == "__main__":
    if sys.argv[1:] == ["alerts"]:
        check_alerts()
    elif len(sys.argv) == 2 and sys.argv[1] in {"splunk", "elk", "graylog"}:
        check_logs(sys.argv[1])
    else:
        raise SystemExit("Использование: python3 scripts/check-stage10.py splunk|elk|graylog|alerts")
