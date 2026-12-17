#!/usr/bin/env bash
# Готовит локальный кластер K3s, запущенный в контейнере k3d.
# Сохраняет инструменты и отдельный kubeconfig в .lab. Повторный вызов
# переиспользует инструменты и поднимает уже существующий кластер.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mkdir -p .lab/bin .lab/vendor

case "$(uname -m)" in
  x86_64) arch=amd64 ;;
  aarch64) arch=arm64 ;;
  *) printf 'Поддерживаются Linux amd64 и arm64.\n' >&2; exit 1 ;;
esac

# Скачиваем только недостающие локальные файлы. Запись через .partial
# помогает отложить окончательное имя до успешной загрузки.
download() {
  local url=$1 target=$2
  if [[ ! -s "$target" ]]; then
    curl --fail --location --silent --show-error --retry 2 "$url" -o "$target.partial"
    mv "$target.partial" "$target"
  fi
}

download "https://github.com/k3d-io/k3d/releases/download/v5.9.0/k3d-linux-$arch" .lab/bin/k3d
download "https://github.com/k3d-io/k3d/releases/download/v5.9.0/checksums.txt" .lab/vendor/k3d-checksums.txt
k3d_hash=$(awk -F '[ /]+' -v name="k3d-linux-$arch" '$NF == name {print $1}' .lab/vendor/k3d-checksums.txt)
printf '%s  %s\n' "$k3d_hash" .lab/bin/k3d | sha256sum --check

kubectl_url="https://dl.k8s.io/release/v1.35.11/bin/linux/$arch/kubectl"
download "$kubectl_url" .lab/bin/kubectl
download "$kubectl_url.sha256" .lab/vendor/kubectl.sha256
printf '%s  %s\n' "$(cat .lab/vendor/kubectl.sha256)" .lab/bin/kubectl | sha256sum --check
chmod 700 .lab/bin/k3d .lab/bin/kubectl

download https://raw.githubusercontent.com/cloudnative-pg/cloudnative-pg/v1.30.3/releases/cnpg-1.30.3.yaml .lab/vendor/cnpg.yaml
download https://github.com/cert-manager/cert-manager/releases/download/v1.21.3/cert-manager.yaml .lab/vendor/cert-manager.yaml
download https://github.com/rabbitmq/cluster-operator/releases/download/v2.23.0/cluster-operator.yml .lab/vendor/rabbitmq.yaml

# На учебном ноутбуке кластер состоит из одного серверного контейнера.
# API Kubernetes и доступ к сайту привязываем к loopback хоста.
# Отключённые встроенные компоненты заменяются конфигурацией проекта.
if ! .lab/bin/k3d cluster list --no-headers | awk '$1 == "university-events" {found=1} END {exit !found}'; then
  .lab/bin/k3d cluster create university-events \
    --image rancher/k3s:v1.35.11-k3s1 \
    --servers 1 --agents 0 --no-lb --timeout 180s \
    --api-port 127.0.0.1:6553 --port 127.0.0.1:8092:30080@server:0:direct \
    --k3s-arg '--disable=traefik,servicelb,metrics-server@server:0' \
    --kubeconfig-update-default=false --kubeconfig-switch-context=false
elif [[ "$(docker inspect --format '{{.State.Running}}' k3d-university-events-server-0)" != true ]]; then
  .lab/bin/k3d cluster start university-events
fi
# Обновляем kubeconfig именно для university-events и ждём Ready у узлов.
# Только после этого имеет смысл применять манифесты приложения.
.lab/bin/k3d kubeconfig get university-events > .lab/kubeconfig
scripts/lab-kubectl.sh wait --for=condition=Ready nodes --all --timeout=120s
