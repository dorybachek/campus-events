#!/usr/bin/env bash
# Выбирает вход для проверок этапов сети и нагрузки. До установки шлюза
# используется обычный HTTP-вход. В защищённом профиле администратор
# Kubernetes открывает временный локальный туннель к внутреннему HAProxy.
# Публичный вход и его защита работают со своей обычной конфигурацией.
set -euo pipefail
cd "$(dirname "$0")/.."
k=scripts/lab-kubectl.sh
entrypoint=$("$k" -n events-edge get service web -o jsonpath='{.spec.selector.app}')
if [[ "$entrypoint" != gateway ]]; then
  export EVENTS_LAB_BASE=http://127.0.0.1:8092
  exec "$@"
fi

# The Kubernetes administrator runs internal checks over an ephemeral loopback port.
forward_log=$(mktemp)
"$k" -n events-edge port-forward --address 127.0.0.1 service/haproxy-http :8080 >"$forward_log" 2>&1 &
forward_pid=$!
# Процесс kubectl port-forward должен жить только вместе с вызываемой
# проверкой. trap завершает его и удаляет временный журнал при выходе.
cleanup() {
  kill "$forward_pid" 2>/dev/null || true
  wait "$forward_pid" 2>/dev/null || true
  rm -f "$forward_log"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# Порт выбирается автоматически. Узнаём его из сообщения kubectl и
# запускаем проверку только после появления реально открытого порта.
for _ in {1..60}; do
  port=$(sed -nE 's/^Forwarding from 127\.0\.0\.1:([0-9]+) -> 8080$/\1/p' "$forward_log")
  if [[ -n "$port" ]]; then break; fi
  if ! kill -0 "$forward_pid" 2>/dev/null; then break; fi
  sleep 0.2
done
if [[ -z "$port" ]]; then
  cat "$forward_log" >&2
  exit 1
fi
export EVENTS_LAB_BASE="http://127.0.0.1:$port"
export EVENTS_LAB_SECURE=1
"$@"
