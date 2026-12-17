#!/usr/bin/env bash
# Обёртка kubectl для этого проекта. Она всегда указывает kubeconfig
# учебного кластера, поэтому текущий контекст системного kubectl не влияет
# на то, куда попадут команды сценариев.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
exec "$root/.lab/bin/kubectl" --kubeconfig "$root/.lab/kubeconfig" "$@"
