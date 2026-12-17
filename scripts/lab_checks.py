"""Checks for the dedicated single-host Kubernetes course lab."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
KUBECTL = ROOT / "scripts/lab-kubectl.sh"
LAB = ROOT / ".lab"
BASE = os.environ.get("EVENTS_LAB_BASE", "http://127.0.0.1:8092")
ORIGIN = "https://127.0.0.1:8092"
session_cookie = None
# Три зоны учебного кластера. Все административные команды идут через
# отдельный kubeconfig проекта, а временные объекты создаются в этих зонах.
EDGE, APP, DATA = "events-edge", "events-app", "events-data"


def kube(*args, timeout=30, **options):
    return subprocess.run(
        [str(KUBECTL), *args], cwd=ROOT, timeout=timeout, check=True, **options,
    )


def output(*args):
    return kube(*args, capture_output=True, text=True).stdout.strip()


# Проверяем статус HTTP явно. Во время контролируемого отказа допустим
# временный 503, но после восстановления снова требуется ответ 200.
def api(path, method="GET", data=None, codes=(200,)):
    body = json.dumps(data).encode() if data is not None else None
    headers = {"Content-Type": "application/json"} if body else {}
    if session_cookie:
        headers.update({"Cookie": session_cookie, "Origin": ORIGIN})
    request = Request(BASE + path, data=body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=10) as response:
            code, body = response.status, response.read()
    except HTTPError as error:
        code, body = error.code, error.read()
    if code not in codes:
        raise RuntimeError(f"{method} {path}: HTTP {code}, expected {codes}: {body[:200]!r}")
    return code, body


# После изменений оператору Kubernetes или базе требуется время.
# Повторяем короткие проверки до готовности или конечного таймаута.
def wait_for(check, description, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = check()
            if result:
                return result
        except (URLError, TimeoutError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            pass
        time.sleep(0.5)
    raise RuntimeError(description)


def primary():
    return output("-n", DATA, "get", "cluster/events-pg", "-o", "jsonpath={.status.currentPrimary}")


def psql(pod, sql, database="events"):
    return output("-n", DATA, "exec", pod, "--", "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
                  "-U", "postgres", "-d", database, "-c", sql)


def sample(title):
    return {
        "title": f"{title} {uuid4().hex[:10]}",
        "description": "Событие для проверки учебного стенда",
        "starts_at": "2030-12-01T12:00:00+03:00",
        "capacity": 4,
    }


def create_event(data):
    return json.loads(api("/api/events", "POST", data, (201,))[1])["id"]


# Этап сегментации. Сохраняем полный снимок актуальных правил, проверяем
# разрешённое соединение из API и запрет из frontend. Затем проверяем,
# что восстановление разрешающей политики возвращает работу записи.
def stage4():
    # Keep the complete effective rules with the run, including the generated API endpoint.
    policies = []
    for namespace in (EDGE, APP, DATA):
        policies.extend(json.loads(output("-n", namespace, "get", "netpol", "-o", "json"))["items"])
    snapshot = [{"namespace": rule["metadata"]["namespace"], "name": rule["metadata"]["name"],
                 "spec": rule["spec"]} for rule in policies]
    entrypoint = output("-n", EDGE, "get", "service/web", "-o", "jsonpath={.spec.selector.app}")
    filename = "stage6-network-policies.json" if entrypoint != "frontend" else "stage4-network-policies.json"
    (LAB / filename).write_text(json.dumps(snapshot, indent=2) + "\n")
    print(f"4.1–4.3: {len(policies)} rules captured in .lab/{filename}")

    pg_ip = output("-n", DATA, "get", "pod", primary(), "-o", "jsonpath={.status.podIP}")
    probe = ["-n", APP, "exec", "deployment/api", "--", "python", "-c",
             "import socket,sys; socket.create_connection((sys.argv[1],5432),2).close()", pg_ip]
    kube(*probe, capture_output=True)
    kube("-n", EDGE, "exec", "deployment/frontend", "--", "busybox", "nc", "-z", "-w", "2",
         "127.0.0.1", "8080", capture_output=True)
    blocked = subprocess.run(
        [str(KUBECTL), "-n", EDGE, "exec", "deployment/frontend", "--",
         "busybox", "nc", "-z", "-w", "2", pg_ip, "5432"],
        cwd=ROOT, capture_output=True, text=True, timeout=8,
    )
    if blocked.returncode != 1 or "command terminated with exit code 1" not in blocked.stderr:
        raise RuntimeError(f"Expected the frontend TCP probe to be denied: {blocked.stderr}")
    print(f"4.4: API connects to PostgreSQL pod {pg_ip}:5432; frontend TCP is denied")

    data = sample("Сетевой сценарий")
    event = create_event(data)
    allow = ROOT / "deploy/k8s/api-postgres.yaml"
    try:
        kube("-n", APP, "delete", "networkpolicy", "api-to-postgres")
        try:
            def denied():
                try:
                    kube(*probe, capture_output=True)
                except subprocess.CalledProcessError as error:
                    return any(marker in error.stderr for marker in (b"TimeoutError", b"ConnectionRefusedError"))
                return False

            wait_for(denied, "API TCP traffic continued after removing the allow rule", timeout=15)
            # Application pools may retain established connections after a policy change.
            psql(primary(), "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename='events'")
            code, _ = api(f"/api/events/{event}", "PUT", data, (502, 503, 504))
            print(f"4.5: legitimate rule removed; write failed with HTTP {code}")
        finally:
            kube("apply", "-f", str(allow))
        wait_for(lambda: api(f"/api/events/{event}", "PUT", data, (200, 502, 503, 504))[0] == 200,
                 "Database access did not recover after restoring the rule")
        print("4.5: allow rule restored; the same write returned HTTP 200")
    finally:
        api(f"/api/events/{event}", "DELETE", codes=(204,))


# Общий сценарий отказоустойчивости. Три независимых измерения записываются
# в JSON, а созданное мероприятие удаляется даже после неудачного теста.
def stage5():
    # Only the dedicated lab is addressable through lab-kubectl and BASE.
    data = sample("Проверка отказоустойчивости")
    event = create_event(data)
    try:
        pg_seconds = postgres_failover(event, data)
        rabbit_seconds = rabbit_failover(event)
        backup_seconds, restore_seconds = backup_restore(event)
        results = {
            "postgres_failover_seconds": pg_seconds, "rabbitmq_failover_seconds": rabbit_seconds,
            "backup_seconds": backup_seconds, "restore_seconds": restore_seconds,
        }
        (LAB / "stage5-results.json").write_text(json.dumps(results, indent=2) + "\n")
    finally:
        api(f"/api/events/{event}", "DELETE", codes=(204,))


# Сверяем primary, реплики и условия синхронной репликации до отказа.
# Время измеряем до момента, когда новая primary снова принимает запись
# через реальный прикладной API.
def postgres_failover(event, data):
    old = primary()
    before = psql(old, "SELECT pg_is_in_recovery()")
    if before != "f":
        raise RuntimeError(f"{old} is not writable")
    wait_for(
        lambda: int(psql(old, "SELECT count(*) FROM pg_stat_replication WHERE state='streaming'")) == 2
        and psql(old, "SHOW synchronous_standby_names") != "",
        "PostgreSQL replicas or synchronous commit configuration were not ready",
    )
    instances = output("-n", DATA, "get", "pods", "-l", "cnpg.io/cluster=events-pg",
                       "-o", "jsonpath={.items[*].metadata.name}").split()
    replica = next(name for name in instances if name != old)
    if psql(replica, "SELECT pg_is_in_recovery()") != "t":
        raise RuntimeError(f"{replica} is not a standby")

    started = time.monotonic()
    # Immediate shutdown skips the checkpoint and leaves crash recovery to PostgreSQL.
    kube("-n", DATA, "exec", old, "--", "sh", "-ec", 'pg_ctl stop -D "$PGDATA" -m immediate -W')
    # Keep the failed primary away long enough to demonstrate promotion instead of reusing it.
    kube("-n", DATA, "delete", "pod", old, "--grace-period=0", "--force", "--ignore-not-found")

    def promoted():
        candidate = primary()
        if not candidate or candidate == old or psql(candidate, "SELECT pg_is_in_recovery()") != "f":
            return False
        code, _ = api(f"/api/events/{event}", "PUT", data, (200, 502, 503, 504))
        return candidate if code == 200 else False

    new = wait_for(promoted, f"PostgreSQL did not promote a standby after losing {old}", timeout=120)
    duration = round(time.monotonic() - started, 2)
    print(f"5.1: {old} → {new}; API write successful after {duration}s")
    kube("-n", DATA, "wait", "cluster/events-pg", "--for=jsonpath={.status.readyInstances}=3", "--timeout=180s",
         timeout=190)
    return duration


def queue(pod):
    raw = output("-n", DATA, "exec", pod, "-c", "rabbitmq", "--", "rabbitmqctl", "-q", "-t", "6", "list_queues",
                 "name", "leader", "members", "online", "messages_ready", "consumers", "--formatter", "json")
    return next(row for row in json.loads(raw) if row["name"] == "event-reports")


def report_state(job):
    return json.loads(api(f"/api/reports/{job}")[1])["state"]


# В очереди должны сохраниться задания, принятые до и после смены лидера.
# Временно останавливаем worker, чтобы увидеть этап публикации отдельно
# от обработки, затем возвращаем одну реплику и проверяем готовность CSV.
def rabbit_failover(event):
    initial = wait_for(
        lambda: (state if len((state := queue("rabbitmq-server-0"))["online"]) == 3 else False),
        "Quorum queue does not have three online members", timeout=120,
    )
    old_node = initial["leader"]
    old_pod = old_node.split("@")[1].split(".")[0]
    observer = next(node.split("@")[1].split(".")[0] for node in initial["members"] if node != old_node)
    restart_value = "{.status.containerStatuses[?(@.name==\"rabbitmq\")].restartCount}"
    old_restarts = int(output("-n", DATA, "get", "pod", old_pod, "-o", f"jsonpath={restart_value}"))
    samples = []
    kube("-n", APP, "scale", "deployment/worker", "--replicas=0")
    try:
        wait_for(lambda: queue(observer)["consumers"] == 0, "The worker did not disconnect")
        first = json.loads(api(f"/api/events/{event}/reports", "POST", codes=(202,))[1])["id"]
        samples.append(first)
        wait_for(lambda: report_state(first) == "queued" and queue(observer)["messages_ready"] >= 1,
                 "No confirmed message before the broker fault")
        started = time.monotonic()
        # Halt the BEAM without flushing or waiting for application shutdown.
        subprocess.run([str(KUBECTL), "-n", DATA, "exec", old_pod, "--",
                        "rabbitmqctl", "eval", "erlang:halt(137, [{flush, false}])."],
                       cwd=ROOT, timeout=20, capture_output=True)
        replacement = wait_for(
            lambda: (state if (state := queue(observer))["leader"] not in (None, "", old_node)
                     and len(state["online"]) >= 2 else False),
            "RabbitMQ did not elect a new queue leader", timeout=90,
        )
        seconds = round(time.monotonic() - started, 2)
        wait_for(
            lambda: int(output("-n", DATA, "get", "pod", old_pod, "-o", f"jsonpath={restart_value}")) > old_restarts,
            "The previous broker leader did not restart",
        )
        second = json.loads(api(f"/api/events/{event}/reports", "POST", codes=(202,))[1])["id"]
        samples.append(second)
        wait_for(lambda: report_state(second) == "queued", "Publication did not recover after leader change")
    finally:
        kube("-n", APP, "scale", "deployment/worker", "--replicas=1")
    for job in samples:
        wait_for(lambda: report_state(job) == "ready", f"Report {job} was not consumed after failover")
        api(f"/api/reports/{job}/csv")
    kube("-n", DATA, "wait", "statefulset/rabbitmq-server",
         "--for=jsonpath={.status.readyReplicas}=3", "--timeout=120s", timeout=130)
    print(f"5.2: {old_node} → {replacement['leader']} in {seconds}s; both CSV jobs delivered")
    return seconds


# Контрольные значения позволяют сравнить исходные и восстановленные
# записи. Они годятся для проверки равенства содержимого в упражнении.
def fingerprint(pod, event):
    return psql(pod, f"""
        SELECT 'event:' || md5(to_jsonb(e)::text) FROM events e WHERE id={event}
        UNION ALL SELECT 'registrations:' || count(*) FROM registrations WHERE event_id={event}
        UNION ALL SELECT 'reports:' || md5(COALESCE(string_agg(to_jsonb(r)::text, '' ORDER BY id), ''))
          FROM report_jobs r WHERE event_id={event}
    """)


# Логическая копия делается через pg_dump текущей primary и
# восстанавливается через pg_restore в отдельном временном pod.
# Прикладная база исходного кластера остаётся рабочей во время проверки.
def backup_restore(event):
    directory = LAB / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive = directory / f"{stamp}-{uuid4().hex[:8]}.dump"
    pg = primary()
    expected = fingerprint(pg, event)
    started = time.monotonic()
    try:
        with os.fdopen(os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            kube("-n", DATA, "exec", pg, "--", "pg_dump", "-Fc", "--no-owner", "--no-acl",
                 "-U", "postgres", "-d", "events", timeout=120, stdout=stream)
    except BaseException:
        # An unsuccessful stream must not be mistaken for a usable backup.
        archive.unlink(missing_ok=True)
        raise
    backup_seconds = round(time.monotonic() - started, 2)

    restore = "restore-" + uuid4().hex[:8]
    pod = {
        "apiVersion": "v1", "kind": "Pod", "metadata": {"name": restore, "namespace": DATA},
        "spec": {
            "restartPolicy": "Never", "automountServiceAccountToken": False,
            "containers": [{
                "name": "postgres", "image": "postgres:17-alpine", "imagePullPolicy": "IfNotPresent",
                "env": [
                    {"name": "POSTGRES_DB", "value": "events"},
                    {"name": "POSTGRES_PASSWORD", "value": uuid4().hex},
                ],
                "readinessProbe": {"exec": {"command": ["pg_isready", "-h", "127.0.0.1", "-d", "events"]},
                                   "periodSeconds": 2},
                "resources": {"requests": {"cpu": "50m", "memory": "64Mi"},
                              "limits": {"cpu": "1", "memory": "256Mi"}},
            }],
        },
    }
    started = time.monotonic()
    kube("create", "-f", "-", input=json.dumps(pod), text=True)
    try:
        kube("-n", DATA, "wait", "pod/" + restore, "--for=condition=Ready", "--timeout=90s", timeout=100)
        with archive.open("rb") as stream:
            kube("-n", DATA, "exec", "-i", restore, "--", "pg_restore", "--exit-on-error",
                 "--no-owner", "--no-acl", "-U", "postgres", "-d", "events", timeout=120, stdin=stream)
        if fingerprint(restore, event) != expected:
            raise RuntimeError("Restored event and report contents differ from the source database")
        restore_seconds = round(time.monotonic() - started, 2)
    finally:
        kube("-n", DATA, "delete", "pod", restore, "--wait=false")
    with archive.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    print(f"5.3: {archive.relative_to(ROOT)} sha256={checksum}; backup {backup_seconds}s, restore {restore_seconds}s")
    return backup_seconds, restore_seconds


# Сначала подтверждаем маршрутизацию по трём репликам через заголовок
# X-API-Backend. Потом проверяем доступность API при замене одного pod
# и возвращение всех трёх готовых реплик.
def stage6():
    def api_pods():
        return json.loads(output("-n", APP, "get", "pods", "-l", "app=api", "-o", "json"))["items"]

    def backends():
        seen = set()
        for _ in range(12):
            with urlopen(BASE + "/api/hello", timeout=5) as response:
                seen.add(response.headers.get("X-API-Backend"))
        return sorted(seen) if None not in seen and len(seen) == 3 else False

    active = wait_for(backends, "HAProxy did not send traffic to three distinct backends", timeout=35)
    old = api_pods()[0]["metadata"]["name"]
    print(f"6.1–6.2: three backends ({', '.join(active)}); removing pod {old}")
    kube("-n", APP, "delete", "pod", old, "--wait=false")
    successful = 0
    failures = 0
    until = time.monotonic() + 8
    while time.monotonic() < until:
        try:
            api("/api/hello")
            successful += 1
        except (RuntimeError, URLError, TimeoutError):
            failures += 1
        time.sleep(0.2)
    def replaced():
        pods = api_pods()
        return len(pods) == 3 and all(pod["metadata"]["name"] != old and any(
            condition["type"] == "Ready" and condition["status"] == "True"
            for condition in pod.get("status", {}).get("conditions", [])
        ) for pod in pods)
    wait_for(replaced, "Kubernetes did not restore three ready API pods")
    wait_for(backends, "HAProxy did not discover the replacement pod")
    results = {"original_pod": old, "backends": active, "successful": successful, "failures": failures}
    (LAB / "stage6-failover.json").write_text(json.dumps(results, indent=2) + "\n")
    print(f"6.2: {successful} successful requests and {failures} errors while Kubernetes replaced the pod")
    if not successful or failures:
        raise RuntimeError("Requests failed during API pod replacement")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("4", "5", "6"))
    options = parser.parse_args()
    if "EVENTS_LAB_BASE" not in os.environ:
        wrapper = ROOT / "scripts/lab-upstream.sh"
        os.execv(wrapper, [str(wrapper), sys.executable, "-u", str(Path(__file__).resolve()), options.stage])
    if os.environ.get("EVENTS_LAB_SECURE") == "1":
        global session_cookie
        password = (LAB / "admin-password").read_text().strip()
        login = Request(BASE + "/api/session", method="POST",
                        headers={"Content-Type": "application/json", "Origin": ORIGIN},
                        data=json.dumps({"username": "admin", "password": password}).encode())
        with urlopen(login, timeout=10) as result:
            session_cookie = result.headers["Set-Cookie"].split(";", 1)[0]
    try:
        {"4": stage4, "5": stage5, "6": stage6}[options.stage]()
    except subprocess.CalledProcessError as exc:
        if exc.stderr:
            print(exc.stderr, file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
