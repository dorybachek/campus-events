"""Manage the local interfaces used to demonstrate monitoring."""

from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import signal
import ssl
import subprocess
import sys
from time import monotonic, sleep
from urllib.parse import urlsplit

from lab_forward import KUBECTL, ROOT


# Сопоставляем имя профиля с видимым интерфейсом. Grafana и Mailpit
# живут отдельно от смены профиля. LINKS добавляет также сайт и
# Prometheus, чтобы показать их текущую доступность в браузере.
SECURITY = "events-security"
JOURNALS = {"graylog": "graylog", "elk": "kibana", "splunk": "splunk"}
SERVICES = {
    "grafana": ("events-monitoring", 3000),
    "mailpit": (SECURITY, 8025),
    "graylog": (SECURITY, 9000),
    "kibana": (SECURITY, 5601),
    "splunk": (SECURITY, 8000),
}
STATE = ROOT / ".lab" / "observability"
LINKS = (
    ("frontend", "События кампуса (сайт)", "/"),
    ("grafana", "Grafana (метрики и дашборды)", "/api/health"),
    ("mailpit", "Mailpit (оповещения)", "/api/v1/info"),
    ("graylog", "Graylog (журналы)", "/api/system/lbstatus"),
    ("kibana", "Kibana (журналы ELK)", "/login"),
    ("splunk", "Splunk (журналы)", "/en-US/account/login"),
    ("prometheus", "Prometheus (метрики)", "/-/ready"),
)


# Проверяем реальный HTTP-ответ, а не только открытый TCP-порт.
# Для HTTPS сайта сверяем сертификат с локальным ca.crt. Таймаут
# нужен, чтобы недоступный интерфейс не задерживал show-links.
def probe_url(url, path):
    parsed = urlsplit(url)
    try:
        if parsed.scheme == "https":
            tls = ssl.create_default_context(cafile=ROOT / ".lab" / "pki" / "ca.crt")
            connection = HTTPSConnection(parsed.hostname, parsed.port, timeout=1, context=tls)
        else:
            connection = HTTPConnection(parsed.hostname, parsed.port, timeout=1)
        try:
            connection.request("GET", path)
            return connection.getresponse().status
        finally:
            connection.close()
    except (OSError, HTTPException):
        return None


# Состояния Deployment помогают отличить остановку сервиса от
# отсутствующего локального проброса. Если кластер выключен,
# show-links всё ещё может проверить локальные адреса.
def deployment_statuses():
    try:
        result = subprocess.run(
            [KUBECTL, "get", "deployments", "-A", "--request-timeout=2s", "-o", "json"],
            cwd=ROOT, check=True, capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    return {
        (item["metadata"]["namespace"], item["metadata"]["name"]): item
        for item in json.loads(result.stdout)["items"]
    }


def unavailable_reason(deployment, status):
    if status is not None:
        return f"интерфейс вернул HTTP {status}"
    if deployment is None:
        return "недоступен"
    if deployment["spec"].get("replicas", 1) == 0:
        return "остановлен"
    if deployment.get("status", {}).get("readyReplicas", 0) > 0:
        return "работает в кластере, локальный адрес недоступен"
    return "ещё не готов"


# Верхняя часть содержит только ссылки на доступные интерфейсы.
# Внизу причины недоступности. HTTP 429 для сайта означает,
# что шлюз отвечает и временно ограничил частоту запросов.
def show_links(app_url):
    interfaces = {
        "frontend": ("events-edge", app_url),
        "prometheus": ("events-monitoring", "http://127.0.0.1:9090"),
        **{name: (namespace, f"http://127.0.0.1:{port}")
           for name, (namespace, port) in SERVICES.items()},
    }
    deployments = deployment_statuses()
    available, unavailable = [], []
    for name, label, path in LINKS:
        namespace, url = interfaces[name]
        deployment = deployments.get((namespace, name))
        stopped = deployment is not None and deployment["spec"].get("replicas", 1) == 0
        status = None if stopped else probe_url(url, path)
        if status is not None and (200 <= status < 400 or (name == "frontend" and status == 429)):
            suffix = " (временно действует лимит запросов)" if status == 429 else ""
            available.append(f"{label} — {url}/{suffix}")
        else:
            reason = unavailable_reason(deployment, status)
            unavailable.append(f"{label} — {reason}")
    print("Доступны из браузера")
    print("\n".join(f"  {line}" for line in available) or "  Нет доступных интерфейсов.")
    print("\nСейчас недоступны из браузера")
    print("\n".join(f"  {line}" for line in unavailable) or "  Все интерфейсы доступны.")


def kubectl(namespace, *args, capture=False):
    return subprocess.run(
        [KUBECTL, "-n", namespace, *args], check=True, cwd=ROOT,
        text=True, capture_output=capture,
    ).stdout


# Проброс ведёт к Kubernetes Service и привязан к loopback.
# Номера портов одновременно используются для ссылок и распознавания
# пробросов, которые эта команда вправе закрыть.
def forward_args(service):
    namespace, port = SERVICES[service]
    return ["-n", namespace, "port-forward", "--address", "127.0.0.1",
            f"service/{service}", f"{port}:{port}"]


# Сравниваем аргументы процесса, включая путь к kubeconfig и параметры
# конкретного сервиса. Это позволяет не останавливать чужой процесс
# только потому, что он слушает тот же номер порта.
def is_forward(process, service):
    try:
        raw_args = (process / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False
    args = [os.fsdecode(arg) for arg in raw_args
            if not arg.startswith(b"--pod-running-timeout=")]
    return args == [
        str(ROOT / ".lab/bin/kubectl"), "--kubeconfig", str(ROOT / ".lab/kubeconfig"),
        *forward_args(service),
    ]


def stop_forward(service):
    for process in Path("/proc").glob("[0-9]*"):
        if not is_forward(process, service):
            continue
        try:
            os.kill(int(process.name), signal.SIGTERM)
        except ProcessLookupError:
            continue
        deadline = monotonic() + 5
        while is_forward(process, service):
            if monotonic() >= deadline:
                raise RuntimeError(f"Не удалось закрыть проброс порта для {service}.")
            sleep(0.1)


# Проброс запускается отдельным процессом с собственным журналом.
# Он переживает завершение команды lab.sh. Ссылку выводим после
# сообщения kubectl о том, что локальный порт уже слушает.
def open_forward(service):
    # Reattach to the current pod even if an earlier forward was opened by hand.
    stop_forward(service)
    _, port = SERVICES[service]
    log = STATE / f"{service}.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            [KUBECTL, *forward_args(service)], cwd=ROOT, stdin=subprocess.DEVNULL,
            stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
        )
    deadline = monotonic() + 15
    while monotonic() < deadline and process.poll() is None:
        if f"Forwarding from 127.0.0.1:{port} ->" in log.read_text(errors="replace"):
            print(f"{service} — http://127.0.0.1:{port}/", flush=True)
            return
        sleep(0.2)
    if process.poll() is None:
        process.terminate()
    raise RuntimeError(f"Не удалось открыть порт {port} для {service}. {log.read_text(errors='replace')}")


def rollout(namespace, service):
    kubectl(namespace, "rollout", "status", f"deployment/{service}", "--timeout=180s")


def set_service(service, replicas):
    namespace, _ = SERVICES[service]
    kubectl(namespace, "scale", f"deployment/{service}", f"--replicas={replicas}")
    rollout(namespace, service)


def desired_replicas(service):
    return kubectl(
        SECURITY, "get", f"deployment/{service}", "--ignore-not-found",
        "-o", "jsonpath={.spec.replicas}", capture=True,
    )


def active_journal():
    active = [profile for profile, service in JOURNALS.items() if desired_replicas(service) == "1"]
    return active[0] if len(active) == 1 else ""


# Если профиль не указан, сначала смотрим текущие Deployment, затем
# последний выбранный профиль. Смена журнала не останавливает
# Grafana или Mailpit. Профиль запоминается после успешного запуска.
def switch_journal(profile=""):
    active = active_journal()
    saved_profile = STATE / "profile"
    saved = saved_profile.read_text().strip() if saved_profile.exists() else ""
    if not profile:
        profile = active or (saved if saved in JOURNALS else "graylog")

    for service in JOURNALS.values():
        if service != JOURNALS[profile]:
            stop_forward(service)
    if active != profile or saved != profile:
        subprocess.run(
            [ROOT / "scripts/deploy-stage10.sh", profile, "--journal-only"], cwd=ROOT, check=True,
        )
    rollout(SECURITY, JOURNALS[profile])
    saved_profile.write_text(profile + "\n")
    open_forward(JOURNALS[profile])


# Общие режимы для показа. observability-on открывает три интерфейса,
# observability-off закрывает их и масштабирует нужные Deployment
# до нуля. close закрывает лишь локальные туннели перед остановкой
# всего кластера через lab.sh stop.
def main(command, profile=""):
    if command == "show-links":
        show_links(profile)
        return
    STATE.mkdir(exist_ok=True)
    if command in {"close", "observability-off"}:
        for service in SERVICES:
            stop_forward(service)
        if command == "observability-off":
            subprocess.run([ROOT / "scripts/deploy-stage10.sh", "off"], cwd=ROOT, check=True)
            for service in ("grafana", "mailpit"):
                set_service(service, 0)
            print("Grafana, Mailpit и системы журналирования остановлены.")
        return

    if command == "observability-on":
        for service in ("grafana", "mailpit"):
            set_service(service, 1)
            open_forward(service)
    switch_journal(profile)


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except RuntimeError as error:
        sys.exit(str(error))
    except subprocess.CalledProcessError as error:
        sys.exit(error.stderr or f"Команда \"{error.cmd[0]}\" завершилась с кодом {error.returncode}.")
