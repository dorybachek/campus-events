#!/usr/bin/env bash
# Подключает HAProxy между входом стенда и frontend/API.
# Балансировщик находит готовые реплики API через DNS Kubernetes и
# распределяет запросы, а статику оставляет frontend.
set -euo pipefail
cd "$(dirname "$0")/.."
k=scripts/lab-kubectl.sh
docker image inspect haproxy:3.2-alpine >/dev/null 2>&1 || docker pull haproxy:3.2-alpine
scripts/lab-import.sh haproxy:3.2-alpine
"$k" -n events-edge create configmap haproxy-config --from-file=deploy/k8s/haproxy.cfg --dry-run=client -o yaml |
  "$k" apply -f -
"$k" apply -f deploy/k8s/stage6.yaml
config_hash=$(sha256sum deploy/k8s/haproxy.cfg | cut -d ' ' -f 1)
"$k" -n events-edge patch deployment haproxy --type=merge \
  -p "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"events.local/config-sha256\":\"$config_hash\"}}}}}"
"$k" -n events-app scale deployment/api --replicas=3
"$k" -n events-edge rollout status deployment/haproxy --timeout=120s
"$k" -n events-app rollout status deployment/api --timeout=120s
"$k" -n events-edge patch service/web --type=merge -p '{"spec":{"selector":{"app":"haproxy"}}}'
# Проверяем новый маршрут до закрепления строгих правил. Если HTML или API
# перестали отвечать, возвращаем базовую сетевую конфигурацию и прежний
# selector веб-сервиса, чтобы пользовательский вход снова работал.
probe=(curl --fail --silent --show-error --max-time 8 --retry-all-errors --retry 8 --retry-delay 1)
if ! "${probe[@]}" http://127.0.0.1:8092/api/hello ||
   ! "${probe[@]}" -o /dev/null http://127.0.0.1:8092/; then
  "$k" apply -f deploy/k8s/policies.yaml
  "$k" -n events-edge patch service/web --type=merge -p '{"spec":{"selector":{"app":"frontend"}}}'
  exit 1
fi
printf '\n'
"$k" apply -f deploy/k8s/stage6-restrict.yaml
"$k" -n events-edge delete networkpolicy frontend-to-api --ignore-not-found
