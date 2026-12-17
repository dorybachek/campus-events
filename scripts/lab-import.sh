#!/usr/bin/env bash
# Переносит образы из Docker на хосте в containerd узла K3s. Кластер
# и Docker используют разные хранилища образов, поэтому после сборки
# локальный тег нужно импортировать отдельно.
set -euo pipefail
case "$(uname -m)" in
  x86_64) platform=linux/amd64 ;;
  aarch64) platform=linux/arm64 ;;
  *) printf 'Поддерживаются Linux amd64 и arm64.\n' >&2; exit 1 ;;
esac
# Save only the running platform. Multi-architecture indexes can reference
# descriptors absent from the host Docker cache.
docker image save --platform "$platform" "$@" |
  docker exec -i k3d-university-events-server-0 ctr -n k8s.io images import --platform "$platform" -
