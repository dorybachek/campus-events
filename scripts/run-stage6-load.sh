#!/usr/bin/env bash
# Два прогона k6 для одной и трёх реплик API при одинаковом профиле нагрузки.
# Для каждого запуска создаётся свой JSON-отчёт. Сценарий проверяет, что
# балансировщик уже видит ожидаемый набор готовых реплик перед тестом.
set -euo pipefail
cd "$(dirname "$0")/.."
k=scripts/lab-kubectl.sh
if [[ -z "${EVENTS_LAB_BASE:-}" ]]; then
  exec scripts/lab-upstream.sh scripts/run-stage6-load.sh "$@"
fi
credentials=()
if [[ "${EVENTS_LAB_SECURE:-}" == 1 ]]; then
  credentials=(-v "$PWD/.lab/admin-password:/events-password:ro")
fi
if ! docker image inspect grafana/k6:2.4.0 >/dev/null 2>&1; then
  docker pull grafana/k6:2.4.0
fi
mkdir -p .lab/load
run_dir=$(mktemp -d .lab/load/run-XXXXXX)
printf 'Отчёты этого прогона будут сохранены в %s\n' "$run_dir"

scale_api() {
  "$k" -n events-app scale deployment/api --replicas="$1"
  "$k" -n events-app rollout status deployment/api --timeout=120s
}

# Ready у pod и фактический состав backend HAProxy обновляются не
# одновременно. Проба ждёт несколько стабильных выборок метрик и
# сверяет их с ответами, прежде чем запустить k6.
await_backends() {
  python3 - "$1" <<'PY'
import os
import re
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen

expected = int(sys.argv[1])
deadline = time.monotonic() + 45
active = set()
stable = 0

def active_backends():
    metrics = subprocess.run(
        [
            "scripts/lab-kubectl.sh", "-n", "events-edge", "exec", "deployment/haproxy",
            "--", "wget", "-qO-", "http://127.0.0.1:8404/metrics",
        ],
        check=True, capture_output=True, text=True, timeout=6,
    ).stdout
    return set(re.findall(
        r'^haproxy_server_status\{proxy="api",server="([^"]+)",state="UP"\} 1$',
        metrics,
        flags=re.MULTILINE,
    ))

def probed_backends():
    instances = set()
    for _ in range(expected * 3):
        with urlopen(os.environ["EVENTS_LAB_BASE"] + "/api/hello", timeout=2) as response:
            instances.add(response.headers.get("X-API-Backend"))
    return instances

while time.monotonic() < deadline:
    try:
        current = active_backends()
        if len(current) != expected:
            stable = 0
        else:
            stable = stable + 1 if current == active else 1
        active = current
        if stable >= 3 and probed_backends() == active:
            print(f"HAProxy: {len(active)} active backends ({', '.join(sorted(active))})")
            break
    except (URLError, TimeoutError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        stable = 0
    time.sleep(1)
else:
    raise SystemExit(f"HAProxy did not stabilize on {expected} backends. Last UP set: {sorted(active)}")
PY
}

# При нештатном завершении восстанавливаем три API-реплики. Прогоны
# записываются отдельно, а ошибка порога одного запуска сохраняется
# в общем коде выхода.
trap 'scale_api 3' EXIT
result=0
for count in 1 3; do
  scale_api "$count"
  await_backends "$count"
  if docker run --rm --user "$(id -u):$(id -g)" --network host -e K6_NO_USAGE_REPORT=true \
      -e EVENTS_LAB_RATE -e EVENTS_LAB_DURATION -e EVENTS_LAB_BASE -e EVENTS_LAB_SECURE \
      "${credentials[@]}" \
      -v "$PWD/deploy/k6/application.js:/app-test.js:ro" \
      grafana/k6:2.4.0 run --quiet /app-test.js | tee "$run_dir/api-$count.json"; then
    printf 'Прогон с числом реплик %s прошёл пороги k6.\n' "$count"
  else
    status=$?
    printf 'Прогон с числом реплик %s завершился с кодом %s.\n' "$count" "$status" >&2
    if (( result == 0 )); then result=$status; fi
  fi
done
trap - EXIT
exit "$result"
