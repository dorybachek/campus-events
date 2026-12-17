#!/usr/bin/env bash
# Разворачивает Prometheus, Grafana и экспортёры. Prometheus собирает
# метрики приложения, хранилищ, шлюза и Kubernetes. Grafana подключается
# к Prometheus через внутренний Service и получает готовый дашборд.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
k=scripts/lab-kubectl.sh
ns=events-monitoring
config=deploy/monitoring
app_image=university-events-app:stage9
images=(
  prom/prometheus:v3.5.1
  grafana/grafana:12.4.3
  prom/node-exporter:v1.10.2
  nginx/nginx-prometheus-exporter:1.5.1
  oliver006/redis_exporter:v1.82.0-alpine
)
for image in "${images[@]}"; do
  docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"
done
docker build -t "$app_image" .
# Проверяем синтаксис Prometheus до применения конфигурации. Для этой
# проверки подходит образ самого Prometheus и доступ к сети не нужен.
docker run --rm --network none --entrypoint /bin/promtool \
  -v "$PWD/$config/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
  "${images[0]}" check config --syntax-only /etc/prometheus/prometheus.yml
scripts/lab-import.sh "$app_image" "${images[@]}"

"$k" create namespace "$ns" --dry-run=client -o yaml | "$k" apply -f -
"$k" apply -f "$config/policies.yaml"
api_ip=$("$k" get service kubernetes -o jsonpath='{.spec.clusterIP}')
node_ip=$("$k" get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}')
"$k" apply -f - <<YAML
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: prometheus-to-kubernetes-api, namespace: $ns}
spec:
  podSelector:
    matchLabels: {app: prometheus}
  policyTypes: [Egress]
  egress:
    - to: [{ipBlock: {cidr: "$api_ip/32"}}]
      ports: [{protocol: TCP, port: 443}]
    - to: [{ipBlock: {cidr: "$node_ip/32"}}]
      ports: [{protocol: TCP, port: 6443}]
YAML
# ServiceAccount Prometheus получает права обнаруживать pod в каждом
# нужном namespace отдельно. Эти права нужны для поиска endpoints
# метрик при появлении новых реплик.
for namespace in events-app events-data events-edge "$ns" kube-system cnpg-system rabbitmq-system cert-manager; do
  "$k" -n "$namespace" create rolebinding events-prometheus-pod-discovery \
    --clusterrole=events-prometheus-pod-discovery --serviceaccount="$ns:prometheus" \
    --dry-run=client -o yaml | "$k" apply -f -
done

# Инициализируем пароль только при первом создании Secret. Контейнер
# Grafana получает значение из Secret, а get-password читает файл .lab.
if ! "$k" -n "$ns" get secret grafana-admin >/dev/null 2>&1; then
  openssl rand -hex 24 | tr -d '\n' > .lab/grafana-password
  "$k" -n "$ns" create secret generic grafana-admin --from-file=password=.lab/grafana-password
fi

"$k" -n "$ns" create configmap grafana-provisioning --from-file="$config/datasource.yaml" \
  --from-file="$config/dashboards.yaml" --dry-run=client -o yaml | "$k" apply -f -
"$k" -n "$ns" create configmap grafana-dashboards --from-file="$config/campus.json" \
  --dry-run=client -o yaml | "$k" apply -f -
"$k" -n events-edge create configmap nginx-metrics --from-file="$config/nginx-metrics.conf" \
  --dry-run=client -o yaml | "$k" apply -f -
"$k" apply -f "$config/workloads.yaml"

# Некоторые файлы ConfigMap монтируются через subPath. Хеш конфигурации
# в шаблоне Deployment помогает заменить старые поды новой версией
# конфигурации, когда её содержимое изменилось.
set_revision() {
  local namespace=$1 deployment=$2 hash=$3
  "$k" -n "$namespace" patch deployment "$deployment" --type=strategic -p \
    "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"events.local/monitoring-revision\":\"$hash\"}}}}}"
}
scripts/configure-lab-prometheus.sh
set_revision "$ns" grafana "$(cat "$config/datasource.yaml" "$config/dashboards.yaml" | sha256sum | cut -d ' ' -f 1)"
app_revision=$(docker image inspect --format '{{.Id}}' "$app_image")
# Эти контейнеры поднимают отдельный listener METRICS_PORT.
# Основной HTTP API и выдача метрик остаются на разных портах.
for component in api worker; do
  "$k" -n events-app patch deployment "$component" --type=strategic -p "$(cat <<JSON
{
  "spec":{"template":{
    "metadata":{"annotations":{"events.local/monitoring-revision":"$app_revision"}},
    "spec":{"containers":[{"name":"$component","image":"$app_image",
      "env":[{"name":"METRICS_PORT","value":"9000"}],
      "ports":[{"name":"metrics","containerPort":9000}]}]}
  }}
}
JSON
)"
done

# Nginx и Redis дополняются экспортёрами, работающими в том же pod.
# Они получают данные через loopback и отдают Prometheus отдельный
# формат метрик, не открывая исходные служебные порты наружу.
nginx_revision=$(sha256sum "$config/nginx-metrics.conf" | cut -d ' ' -f 1)
"$k" -n events-edge patch deployment frontend --type=strategic -p "$(cat <<JSON
{
  "spec":{"template":{
    "metadata":{"annotations":{"events.local/monitoring-revision":"$nginx_revision"}},
    "spec":{
      "volumes":[{"name":"nginx-metrics","configMap":{"name":"nginx-metrics"}}],
      "containers":[
        {"name":"nginx","volumeMounts":[{"name":"nginx-metrics","mountPath":"/etc/nginx/conf.d/metrics.conf","subPath":"nginx-metrics.conf","readOnly":true}]},
        {"name":"nginx-exporter","image":"${images[3]}","imagePullPolicy":"Never",
         "args":["--nginx.scrape-uri=http://127.0.0.1:8081/stub_status"],
         "ports":[{"name":"metrics","containerPort":9113}],
         "securityContext":{"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}},
         "resources":{"requests":{"cpu":"10m","memory":"16Mi"},"limits":{"cpu":"100m","memory":"64Mi"}}}
      ]
    }
  }}
}
JSON
)"
"$k" -n events-data patch deployment redis --type=strategic -p "$(cat <<JSON
{
  "spec":{"template":{"spec":{"containers":[
    {"name":"redis-exporter","image":"${images[4]}","imagePullPolicy":"Never",
     "args":["--redis.addr=redis://127.0.0.1:6379"],
     "ports":[{"name":"metrics","containerPort":9121}],
     "securityContext":{"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}},
     "resources":{"requests":{"cpu":"10m","memory":"16Mi"},"limits":{"cpu":"100m","memory":"64Mi"}}}
  ]}}}
}
JSON
)"
scripts/deploy-gateway.sh 8
"$k" -n events-app rollout status deployment/api --timeout=120s
"$k" -n events-app rollout status deployment/worker --timeout=120s
"$k" -n events-edge rollout status deployment/frontend --timeout=120s
"$k" -n events-data rollout status deployment/redis --timeout=120s
"$k" -n "$ns" rollout status daemonset/node-exporter --timeout=120s
"$k" -n "$ns" rollout status deployment/prometheus --timeout=120s
"$k" -n "$ns" rollout status deployment/grafana --timeout=120s
