#!/usr/bin/env bash
# Первая установка прикладных компонентов в Kubernetes. Скрипт загружает
# операторы базовых сервисов, создаёт пространства имён со строгими сетевыми
# правилами, передаёт схему PostgreSQL и запускает API, worker и Nginx.
set -euo pipefail
cd "$(dirname "$0")/.."
k=scripts/lab-kubectl.sh
deployment=deploy/k8s

# API и worker используют один образ Python с разными командами запуска.
# Frontend собирается отдельно. Базовые образы тоже импортируются
# в локальный узел, чтобы он мог стартовать без повторной загрузки.
docker build -t university-events-app:lab .
docker build -t university-events-frontend:lab frontend
images=(
  redis:7-alpine rabbitmq:4-management-alpine postgres:17-alpine
)
for image in "${images[@]}"; do
  docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"
done
for image in ghcr.io/cloudnative-pg/cloudnative-pg:1.30.3 \
  ghcr.io/rabbitmq/cluster-operator:2.23.0 ghcr.io/cloudnative-pg/postgresql:17.12-minimal-trixie; do
  if docker image inspect "$image" >/dev/null 2>&1; then images+=("$image"); fi
done
scripts/lab-import.sh university-events-app:lab university-events-frontend:lab "${images[@]}"

# Сначала устанавливаем контроллеры и их типы ресурсов. Только после
# готовности контроллеров создаём управляемые экземпляры БД и брокера.
"$k" apply --server-side -f .lab/vendor/cert-manager.yaml
"$k" rollout status -n cert-manager deployment/cert-manager-webhook --timeout=240s
"$k" apply --server-side -f .lab/vendor/cnpg.yaml -f .lab/vendor/rabbitmq.yaml
"$k" rollout status -n cnpg-system deployment/cnpg-controller-manager --timeout=240s
"$k" rollout status -n rabbitmq-system deployment/rabbitmq-cluster-operator --timeout=240s
"$k" apply -f "$deployment/namespaces.yaml" -f "$deployment/policies.yaml" -f "$deployment/api-postgres.yaml"

# Permit only the Kubernetes API endpoint for data components that use discovery,
# primary leases and configuration Secrets. Match both sides of Service DNAT.
api_ip=$("$k" get service kubernetes -o jsonpath='{.spec.clusterIP}')
node_ip=$("$k" get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}')
"$k" apply -f - <<YAML
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: data-to-kubernetes-api
  namespace: events-data
spec:
  podSelector:
    matchExpressions:
      - {key: cnpg.io/cluster, operator: In, values: [events-pg]}
  policyTypes: [Egress]
  egress:
    - to: [{ipBlock: {cidr: "$api_ip/32"}}]
      ports: [{protocol: TCP, port: 443}]
    - to: [{ipBlock: {cidr: "$node_ip/32"}}]
      ports: [{protocol: TCP, port: 6443}]
YAML

"$k" -n events-data create configmap postgres-schema --from-file=db/001_schema.sql --dry-run=client -o yaml |
  "$k" apply -f -

# Пароли и токен создаются один раз в Kubernetes Secret. Повторное
# развёртывание сохраняет значения, используемые работающими сервисами.
if ! "$k" -n events-data get secret postgres-app >/dev/null 2>&1; then
  python3 -c 'import json,secrets; print(json.dumps({
      "apiVersion":"v1", "kind":"Secret", "metadata":{"name":"postgres-app"},
      "type":"kubernetes.io/basic-auth",
      "stringData":{"username":"events","password":secrets.token_hex(24)}
  }))' | "$k" -n events-data create -f -
fi
if ! "$k" -n events-app get secret worker-credentials >/dev/null 2>&1; then
  python3 -c 'import json,secrets; print(json.dumps({
      "apiVersion":"v1", "kind":"Secret","metadata":{"name":"worker-credentials"},
      "stringData":{"WORKER_TOKEN":secrets.token_hex(24)}
  }))' | "$k" -n events-app create -f -
fi

"$k" apply -f "$deployment/data.yaml"
for attempt in {1..90}; do
  if "$k" -n events-data get secret rabbitmq-default-user >/dev/null 2>&1; then break; fi
  sleep 2
done

# Pod может получить Secret только из своего namespace. Передаём в
# events-app минимальный набор полей, нужных для подключения к базе
# и брокеру. Данные идут через stdin и stdout между командами,
# а не через открытые файлы в репозитории.
mirror_secret() {
  local original=$1 target=$2 source_key=$3 target_key=$4
  "$k" -n events-data get secret "$original" -o json |
    python3 -c 'import json, sys
src = json.load(sys.stdin)["data"]
target, source_key, target_key = sys.argv[1:]
values = {target_key: src[source_key]}
if target == "broker-credentials":
    values["RABBITMQ_USER"] = src["username"]
print(json.dumps({"apiVersion":"v1","kind":"Secret","metadata":{"name":target},"data":values}))' \
    "$target" "$source_key" "$target_key" |
    "$k" -n events-app apply -f -
}
mirror_secret postgres-app api-credentials password PGPASSWORD
mirror_secret rabbitmq-default-user broker-credentials password RABBITMQ_PASSWORD

"$k" -n events-edge create configmap nginx-config --from-file=default.conf="$deployment/stage4-nginx.conf" --dry-run=client -o yaml |
  "$k" apply -f -
# После выдачи реквизитов запускаем приложения и ждём готовности ресурсов.
# Проверка hello-world проходит через опубликованный HTTP-вход этапа 4.
"$k" apply -f "$deployment/app.yaml" -f "$deployment/edge.yaml"
"$k" -n events-data wait --for=condition=Ready cluster/events-pg --timeout=300s
"$k" -n events-data rollout status statefulset/rabbitmq-server --timeout=300s
"$k" -n events-app rollout status deployment/api --timeout=180s
"$k" -n events-edge rollout status deployment/frontend --timeout=120s
curl --fail --silent --show-error --retry-all-errors --retry 8 --retry-delay 1 --max-time 5 \
  http://127.0.0.1:8092/api/hello
printf '\n'
