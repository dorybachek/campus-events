#!/usr/bin/env bash
# Собирает ConfigMap Prometheus из файлов конфигурации. Если Alertmanager
# уже установлен, добавляет правила оповещений и описание его адреса.
set -euo pipefail
cd "$(dirname "$0")/.."
k=scripts/lab-kubectl.sh
files=(deploy/monitoring/prometheus.yml)
if [[ -n $("$k" -n events-security get service alertmanager --ignore-not-found -o name 2>/dev/null) ]]; then
  # Prometheus читает условия срабатывания из security.rules.yml,
  # а адрес доставки получает через обнаружение целей из alertmanagers.json.
  files+=(deploy/security-monitoring/security.rules.yml deploy/security-monitoring/alertmanagers.json)
fi
arguments=()
for file in "${files[@]}"; do
  arguments+=(--from-file="$file")
done
"$k" -n events-monitoring create configmap prometheus-config "${arguments[@]}" \
  --dry-run=client -o yaml | "$k" apply -f -
# Хеш собранных файлов обновляет шаблон pod, если содержимое изменилось.
# Первый деплой ещё может не иметь объекта Deployment.
if "$k" -n events-monitoring get deployment prometheus >/dev/null 2>&1; then
  revision=$(cat "${files[@]}" | sha256sum | cut -d ' ' -f 1)
  "$k" -n events-monitoring patch deployment prometheus --type=merge -p \
    "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"events.local/monitoring-revision\":\"$revision\"}}}}}"
fi
