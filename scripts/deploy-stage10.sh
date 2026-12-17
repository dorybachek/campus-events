#!/usr/bin/env bash
# Подключает журналирование и оповещения поверх Prometheus. Общие компоненты
# — Vector для логов, Alertmanager для уведомлений и Mailpit для просмотра
# почты. Логи принимают ELK, Graylog или Splunk. В учебной VM работает
# один профиль журналирования, чтобы укладываться в доступную память.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
k=scripts/lab-kubectl.sh
config=deploy/security-monitoring
ns=events-security
profile=${1:-}
mode=${2:-}
case "$profile:$mode" in common:|off:|splunk:|elk:|graylog:|splunk:--journal-only|elk:--journal-only|graylog:--journal-only) ;; *)
  printf 'Укажите common, off, splunk, elk или graylog. Для смены журнала можно добавить --journal-only.\n' >&2
  exit 2 ;;
esac

# Переключение профилей включает изменение нескольких Deployment.
# Блокировка не даёт двум таким операциям пересечься.
exec 9>.lab/stage10-deploy.lock
flock 9

wait_deployment() {
  local name=$1
  "$k" -n "$ns" rollout status "deployment/$name" --timeout=10m
}

# Профиль состоит из нескольких сервисов. Масштабирование до нуля
# освобождает память и сохраняет PVC. При повторном включении
# индексы и настройки остаются доступны.
stop_other_profiles() {
  local keep=$1 candidate name found
  local -a deployments
  for candidate in splunk elk graylog; do
    [[ "$candidate" != "$keep" ]] || continue
    case "$candidate" in
      splunk) deployments=(splunk) ;;
      elk) deployments=(logstash kibana elasticsearch) ;;
      graylog) deployments=(graylog graylog-search mongo) ;;
    esac
    for name in "${deployments[@]}"; do
      found=$("$k" -n "$ns" get "deployment/$name" --ignore-not-found -o name)
      if [[ -n "$found" ]]; then
        "$k" -n "$ns" scale "$found" --replicas=0
        wait_deployment "$name"
      fi
    done
  done
}

if [[ "$profile" == off ]]; then
  stop_other_profiles ""
  exit 0
fi

if [[ -z "$mode" ]]; then
  "$k" -n events-monitoring get deployment prometheus >/dev/null
else
  "$k" -n "$ns" get deployment/vector >/dev/null
fi

# Если образы уже есть в кэше, можно переиспользовать их. Graylog
# дополнительно требует локальный образ OpenSearch.
scripts/stage10-image-cache.sh restore-if-needed "$profile"
if [[ "$profile" == graylog ]]; then
  scripts/prepare-stage10-opensearch.sh
fi

# Записываем контрольную сумму файла в шаблон pod. Изменение хеша
# запускает замену pod и загрузку обновлённой конфигурации.
revision() {
  local name=$1 file=$2 hash
  hash=$(sha256sum "$file" | cut -d ' ' -f 1)
  "$k" -n "$ns" patch deployment "$name" --type=merge \
    -p "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"events.local/security-revision\":\"$hash\"}}}}}"
}

if [[ -z "$mode" ]]; then
  # При полной настройке создаём общие компоненты и правила доставки.
  # При основном переключении journal-only этот блок пропускается,
  # чтобы не менять текущую работу Alertmanager и Mailpit.
  "$k" create namespace "$ns" --dry-run=client -o yaml | "$k" apply -f -
  "$k" apply -f "$config/policies.yaml"
  python3 scripts/stage10_credentials.py
  for item in vector.yaml alertmanager.yml; do
    "$k" -n "$ns" create configmap "${item%.*}-config" --from-file="$config/$item" \
      --dry-run=client -o yaml | "$k" apply -f -
  done

  api_ip=$("$k" get service kubernetes -o jsonpath='{.spec.clusterIP}')
  node_ip=$("$k" get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}')
  "$k" apply -f - <<YAML
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: vector-to-kubernetes-api, namespace: $ns}
spec:
  podSelector:
    matchLabels: {app: vector}
  policyTypes: [Egress]
  egress:
    - to: [{ipBlock: {cidr: "$api_ip/32"}}]
      ports: [{protocol: TCP, port: 443}]
    - to: [{ipBlock: {cidr: "$node_ip/32"}}]
      ports: [{protocol: TCP, port: 6443}]
YAML

  "$k" -n "$ns" apply -f "$config/common.yaml"
  revision vector "$config/vector.yaml"
  revision alertmanager "$config/alertmanager.yml"
  scripts/configure-lab-prometheus.sh
fi

if [[ "$profile" != common ]]; then
  if [[ "$profile" == elk ]]; then
    "$k" -n "$ns" create configmap logstash-config --from-file="$config/logstash.conf" \
      --dry-run=client -o yaml | "$k" apply -f -
  elif [[ "$profile" == splunk ]]; then
    "$k" -n "$ns" create configmap splunk-defaults --from-file="$config/splunk-defaults.yml" \
      --dry-run=client -o yaml | "$k" apply -f -
  fi
  "$k" -n "$ns" apply -f "$config/$profile.yaml"
  if [[ "$profile" == elk ]]; then
    revision logstash "$config/logstash.conf"
  fi

  # Освобождаем память до запуска нового набора сервисов. В ELK
  # и Graylog сначала ждём хранилища, затем поднимаем обработчики
  # и интерфейсы поиска и применяем начальные настройки.
  stop_other_profiles "$profile"

  case "$profile" in
    elk)
      "$k" -n "$ns" scale deployment elasticsearch --replicas=1
      wait_deployment elasticsearch
      python3 scripts/stage10_admin.py elastic
      "$k" -n "$ns" scale deployment logstash kibana --replicas=1
      wait_deployment logstash
      wait_deployment kibana
      python3 scripts/stage10_admin.py kibana
      ;;
    graylog)
      "$k" -n "$ns" scale deployment graylog-search mongo --replicas=1
      wait_deployment graylog-search
      wait_deployment mongo
      "$k" -n "$ns" scale deployment graylog --replicas=1
      wait_deployment graylog
      python3 scripts/stage10_admin.py graylog
      ;;
    splunk)
      "$k" -n "$ns" scale deployment splunk --replicas=1
      wait_deployment splunk
      ;;
  esac
fi
if [[ -z "$mode" ]]; then
  for name in vector alertmanager mailpit; do
    wait_deployment "$name"
  done
  "$k" -n events-monitoring rollout status deployment/prometheus --timeout=120s
fi
