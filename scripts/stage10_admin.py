"""Configure backend accounts and input pipelines after startup."""

import base64
import json
import sys
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from lab_forward import forward
from stage10_credentials import NAMESPACE, read_credentials


# Клиенты поисковых API получают локальные учётные данные, сформированные
# stage10_credentials.py. Фактические пароли не включаются в вывод.
def basic(user, password):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def request(url, headers, *, method="GET", data=None, context=None):
    headers = dict(headers)
    if isinstance(data, dict):
        data = json.dumps(data).encode()
        headers.setdefault("Content-Type", "application/json")
    with urlopen(Request(url, headers=headers, method=method, data=data), timeout=20, context=context) as response:
        return response.read()


def json_request(url, headers, **kwargs):
    raw = request(url, headers, **kwargs)
    return json.loads(raw) if raw else None


# Компонент может начинать отвечать до завершения своей инициализации.
# Ждём конечный результат ограниченное время и сообщаем последнюю ошибку.
def until(check, timeout=120, retry_http=(404, 502, 503, 504)):
    deadline = monotonic() + timeout
    while True:
        try:
            return check()
        except (AssertionError, URLError, TimeoutError) as error:
            if isinstance(error, HTTPError):
                if error.code not in retry_http:
                    raise
                error.close()
            if monotonic() >= deadline:
                raise
            sleep(3)


# Готовим роли, индексный шаблон и политику хранения Elasticsearch до
# старта потребителя Logstash. Обычная запись логов использует
# узкую роль с разрешениями для campus-logs-*.
def setup_elastic(credentials):
    with forward("elasticsearch", 9200, namespace=NAMESPACE) as base:
        headers = basic("elastic", credentials["ELASTIC_PASSWORD"])
        until(lambda: json_request(base + "/_cluster/health?wait_for_status=yellow", headers),
              retry_http=(401, 404, 502, 503, 504))
        updates = (
            ("/_security/user/kibana_system/_password", {"password": credentials["KIBANA_PASSWORD"]}),
            ("/_security/role/campus_logstash", {"indices": [
                {"names": ["campus-logs-*"], "privileges": ["create_index", "write"]}
            ], "cluster": ["monitor"]}),
            ("/_security/user/campus_logstash", {
                "password": credentials["LOGSTASH_PASSWORD"], "roles": ["campus_logstash"],
            }),
            ("/_ilm/policy/campus-logs", {
                "policy": {"phases": {"delete": {"min_age": "7d", "actions": {"delete": {}}}}},
            }),
            ("/_index_template/campus-logs", {
                "index_patterns": ["campus-logs-*"],
                "template": {
                    "settings": {"number_of_shards": 1, "number_of_replicas": 0,
                                 "index.lifecycle.name": "campus-logs"},
                    "mappings": {"properties": {
                        key: {"type": kind}
                        for key, kind in (
                            ("component", "keyword"), ("namespace", "keyword"), ("pod", "keyword"),
                            ("stream", "keyword"), ("node", "keyword"), ("http_status", "integer"),
                            ("timestamp", "date"), ("@timestamp", "date"), ("message", "text"),
                        )
                    }},
                },
            }),
        )
        for path, data in updates:
            json_request(base + path, headers, method="PUT", data=data)


# Создаём представление данных для campus-logs-*, чтобы в Discover
# сразу были доступны журналы кампуса и поля поиска.
def setup_kibana(credentials):
    headers = basic("elastic", credentials["ELASTIC_PASSWORD"])
    headers["kbn-xsrf"] = "campus-lab"
    with forward("kibana", 5601, namespace=NAMESPACE) as base:
        url = base + "/api/data_views/data_view/campus-logs"
        try:
            until(lambda: json_request(base + "/api/status", headers))
            json_request(url, headers)
        except HTTPError as error:
            if error.code != 404:
                raise
            error.close()
            json_request(base + "/api/data_views/data_view", headers, method="POST", data={
                "data_view": {"id": "campus-logs", "name": "События кампуса", "title": "campus-logs-*",
                              "timeFieldName": "@timestamp", "allowNoIndex": True},
            })
        json_request(base + "/api/data_views/default", headers, method="POST", data={
            "data_view_id": "campus-logs", "force": True,
        })


# Находим существующий вход GELF HTTP или настраиваем его через локальный
# API Graylog. Vector отправляет сообщения именно в этот вход.
def setup_graylog(credentials):
    headers = basic("admin", credentials["GRAYLOG_PASSWORD"])
    headers["X-Requested-By"] = "campus-lab"
    with forward("graylog", 9000, namespace=NAMESPACE) as base:
        url = base + "/api/system/inputs"
        inputs = until(lambda: json_request(url, headers))
        existing = next((item for item in inputs["inputs"] if item["title"] == "Campus GELF"), None)
        payload = {
            "title": "Campus GELF",
            "type": "org.graylog2.inputs.gelf.http.GELFHttpInput",
            "global": True,
            "configuration": {
                "bind_address": "0.0.0.0", "port": 12201, "enable_bulk_receiving": True,
                "max_chunk_size": 2097152, "decompress_size_limit": 2097152,
                "number_worker_threads": 2, "tls_enable": False, "enable_cors": False,
                "authorization_header_name": "Authorization",
                "authorization_header_value": {"set_value": "Bearer " + credentials["GRAYLOG_GELF_TOKEN"]},
            },
        }
        if existing is None:
            json_request(url, headers, method="POST", data=payload)
        elif existing["attributes"].get("authorization_header_name") != "Authorization":
            json_request(url + "/" + existing["id"], headers, method="PUT", data=payload)


if __name__ == "__main__":
    command = {"elastic": setup_elastic, "kibana": setup_kibana, "graylog": setup_graylog}[sys.argv[1]]
    command(read_credentials())
