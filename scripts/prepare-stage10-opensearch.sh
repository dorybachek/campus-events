#!/usr/bin/env bash
# Готовит образ OpenSearch для профиля Graylog. Берёт готовый образ из
# containerd или Docker. Если его ещё нет, скачивает архив OpenSearch,
# проверяет подпись и собирает локальный образ из подписанного дистрибутива.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
image=university-events-opensearch:2.19.6
ready=$(docker exec k3d-university-events-server-0 ctr -n k8s.io images check -q)
if grep -Fxq "docker.io/library/$image" <<< "$ready"; then
  exit 0
fi
if ! docker image inspect "$image" >/dev/null 2>&1; then
  case "$(uname -m)" in
    x86_64) archive_arch=x64 ;;
    aarch64) archive_arch=arm64 ;;
    *) printf 'Архив OpenSearch доступен для Linux amd64 и arm64.\n' >&2; exit 2 ;;
  esac
  directory=.lab/stage10/opensearch
  basename="opensearch-min-2.19.6-linux-$archive_arch.tar.gz"
  url="https://artifacts.opensearch.org/releases/core/opensearch/2.19.6/$basename"
  mkdir -p "$directory"
  archive="$directory/$basename"
  if [[ ! -s "$archive" ]]; then
    curl --fail --location --retry 3 --continue-at - --output "$archive.part" "$url"
    mv "$archive.part" "$archive"
  fi
  build_dir=$(mktemp -d "$directory/build-XXXXXX")
  trap 'rm -rf "$build_dir"' EXIT
  mkdir -m 700 "$build_dir/keys" "$build_dir/context"
  curl --fail --silent --show-error --location --retry 3 --output "$build_dir/signature" "$url.sig"
  curl --fail --silent --show-error --location --retry 3 --output "$build_dir/release.pgp" \
    https://artifacts.opensearch.org/publickeys/opensearch.pgp
  gpg --homedir "$build_dir/keys" --batch --import "$build_dir/release.pgp" >/dev/null
  # Проверяем подпись архива и ожидаемый отпечаток ключа. Docker
  # получает архив только после успешной проверки обоих условий.
  verification=$(gpg --homedir "$build_dir/keys" --batch --status-fd 1 \
    --verify "$build_dir/signature" "$archive")
  signer=$(awk '$2 == "VALIDSIG" {print $3}' <<< "$verification")
  [[ "$signer" == 21873199B1030FCD49DA83F8C2EE2AF6542C03B4 ]]
  ln "$archive" "$build_dir/context/opensearch.tar.gz"
  docker build -f deploy/security-monitoring/Dockerfile.opensearch -t "$image" "$build_dir/context"
fi
scripts/lab-import.sh "$image"
