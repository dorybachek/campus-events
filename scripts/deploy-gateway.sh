#!/usr/bin/env bash
# Разворачивает Caddy перед HAProxy. Этап 7 использует TLS и IP ACL,
# этап 8 добавляет Coraza WAF и ограничение частоты запросов. Шлюз получает
# сертификат и конфигурацию из отдельных ресурсов Kubernetes.
set -euo pipefail
cd "$(dirname "$0")/.."
k=scripts/lab-kubectl.sh
stage=${1:-}
case "$stage" in
  7|8) ;;
  *) printf 'Укажите этап 7 или 8.\n' >&2; exit 2 ;;
esac
current_image=$("$k" -n events-edge get deployment gateway --ignore-not-found \
  -o 'jsonpath={.spec.template.spec.containers[?(@.name=="caddy")].image}')
# Если стенд уже дошёл до WAF, повтор этапа 7 не снимает эту защиту.
# Тег активного образа помогает выбрать нужный Caddyfile.
if [[ "$stage" == 7 && "$current_image" == university-events-waf:stage8 ]]; then
  stage=8
  printf 'На шлюзе уже этап 8. Применяю конфигурацию с WAF.\n'
fi
case "$stage" in
  7) image=caddy:2.11.9-alpine ;;
  8) image=university-events-waf:stage8 ;;
esac

if ! docker image inspect "$image" >/dev/null 2>&1; then
  if [[ "$stage" == 8 ]]; then
    docker build -t "$image" deploy/gateway
  else
    docker pull "$image"
  fi
fi
scripts/lab-import.sh "$image"
docker_gateway=$(docker network inspect k3d-university-events --format '{{range .IPAM.Config}}{{.Gateway}}{{end}}')
[[ -n "$docker_gateway" ]]
admin_ips="${EVENTS_ADMIN_IPS:-$docker_gateway/32 127.0.0.1/32}"

# Validate against the same Caddy binary and certificate material that the pod will use.
# До замены конфигурации проверяем её тем же Caddy, который будет
# запускаться в pod, включая плагины, сертификат и переменные среды.
docker run --rm --network none --entrypoint caddy -e "ADMIN_IPS=$admin_ips" \
  -v "$PWD/deploy/gateway/stage$stage.Caddyfile:/etc/caddy/Caddyfile:ro" \
  -v "$PWD/deploy/gateway/upstream.caddy:/etc/caddy/upstream.caddy:ro" \
  -v "$PWD/.lab/pki/gateway.crt:/run/tls/tls.crt:ro" \
  -v "$PWD/.lab/pki/gateway.key:/run/tls/tls.key:ro" \
  "$image" validate --config /etc/caddy/Caddyfile --adapter caddyfile
"$k" -n events-edge create configmap gateway-config --dry-run=client -o yaml \
  --from-file=Caddyfile="deploy/gateway/stage$stage.Caddyfile" --from-file=deploy/gateway/upstream.caddy |
  "$k" apply -f -
"$k" -n events-edge create configmap gateway-settings --dry-run=client -o yaml --from-literal=ADMIN_IPS="$admin_ips" |
  "$k" apply -f -
# После готовности шлюза меняем Service web, чтобы NodePort вёл на
# Caddy. Последняя политика оставляет шлюзу разрешённый вход в HAProxy.
if ! "$k" -n events-edge get deployment gateway >/dev/null 2>&1; then
  "$k" apply -f deploy/k8s/gateway.yaml
fi
config_hash=$(cat "deploy/gateway/stage$stage.Caddyfile" deploy/gateway/upstream.caddy | sha256sum | cut -d ' ' -f1)
metrics_port='[]'
if [[ "$stage" == 8 ]]; then
  metrics_port='[{"name":"metrics","containerPort":9180}]'
fi
"$k" -n events-edge patch deployment gateway --type=strategic \
  -p "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"events.local/config-sha256\":\"$config_hash\",\"events.local/admin-ips\":\"$admin_ips\"}},\"spec\":{\"containers\":[{\"name\":\"caddy\",\"image\":\"$image\",\"imagePullPolicy\":\"Never\",\"ports\":$metrics_port}]}}}}"
"$k" -n events-edge rollout status deployment/gateway --timeout=120s
"$k" -n events-edge patch service/web --type=merge \
  -p '{"spec":{"selector":{"app":"gateway"},"ports":[{"name":"https","port":8443,"targetPort":"https","nodePort":30080}]}}'
"$k" apply -f deploy/k8s/gateway-only-haproxy.yaml
