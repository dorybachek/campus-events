#!/usr/bin/env bash
# Сохраняет заранее подготовленные образы журналирования из containerd
# в .lab. Такой архив можно загрузить обратно после очистки кэша или
# переноса на узел той же архитектуры без повторного скачивания всех слоёв.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077

case "$(uname -m)" in
  x86_64) platform=linux/amd64 ;;
  aarch64) platform=linux/arm64 ;;
  *) printf 'Поддерживаются Linux amd64 и arm64.\n' >&2; exit 1 ;;
esac

node=k3d-university-events-server-0
archive=".lab/stage10/images-${platform#linux/}.tar"

list_images() {
  awk '$1 == "image:" {
    if ($2 ~ /\//) print $2
    else print "docker.io/library/" $2
  }' "$@" | sort -u
}

# Проверка SHA-256 обнаруживает неполный или повреждённый архив до
# импорта. Образы отправляются в хранилище K3s, которое использует kubelet.
restore() {
  sha256sum --check "$archive.sha256"
  docker exec -i "$node" ctr -n k8s.io images import --platform "$platform" - < "$archive"
}

case "${1:-}" in
  save)
    mkdir -p .lab/stage10
    required=$(list_images deploy/security-monitoring/{common,elk,graylog,splunk}.yaml)
    mapfile -t images <<< "$required"
    ready=$(docker exec "$node" ctr -n k8s.io images check -q)
    for image in "${images[@]}"; do
      if ! grep -Fxq "$image" <<< "$ready"; then
        printf 'Образ не готов к сохранению: %s\n' "$image" >&2
        exit 1
      fi
    done
    # Экспортируем во временный файл. Готовое имя появляется только
    # после успешной выгрузки, затем пишется контрольная сумма.
    partial=$(mktemp "${archive}.XXXXXX")
    trap 'rm -f "$partial"' EXIT
    docker exec "$node" ctr -n k8s.io images export --platform "$platform" - "${images[@]}" > "$partial"
    mv "$partial" "$archive"
    sha256sum "$archive" > "$archive.sha256"
    printf 'Образы сохранены в %s\n' "$archive"
    ;;
  restore)
    restore
    ;;
  restore-if-needed)
    manifests=(deploy/security-monitoring/common.yaml)
    case "${2:-}" in
      common) ;;
      graylog|elk|splunk) manifests+=("deploy/security-monitoring/$2.yaml") ;;
      *) printf 'Укажите common, graylog, elk или splunk.\n' >&2; exit 2 ;;
    esac
    [[ -s "$archive" && -s "$archive.sha256" ]] || exit 0
    required=$(list_images "${manifests[@]}")
    ready=$(docker exec "$node" ctr -n k8s.io images check -q)
    while IFS= read -r image; do
      if ! grep -Fxq "$image" <<< "$ready"; then
        printf 'Восстанавливаю образы журналирования из %s\n' "$archive"
        restore
        break
      fi
    done <<< "$required"
    ;;
  *)
    printf 'Используйте save, restore или restore-if-needed ПРОФИЛЬ.\n' >&2
    exit 2
    ;;
esac
