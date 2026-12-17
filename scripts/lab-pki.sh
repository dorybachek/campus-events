#!/usr/bin/env bash
# Управляет местным центром сертификации и сертификатом Caddy. init создаёт
# PKI и публикует сертификат, rotate меняет серверный ключ и сертификат,
# revoke обновляет список отозванных сертификатов (CRL). Файлы находятся
# в .lab/pki, а для доверия браузеру передаётся публичный ca.crt.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
config="$root/deploy/gateway/openssl.cnf"
k="$root/scripts/lab-kubectl.sh"
umask 077
mkdir -p "$root/.lab/pki/issued"
cd "$root/.lab/pki"

# Новый закрытый ключ хранится во временной папке. Выпускаем
# сертификат через локальную CA и проверяем имя 127.0.0.1
# до замены рабочих файлов.
issue() {
  local work
  work=$(mktemp -d)
  trap 'rm -f "$work/key.pem" "$work/request.pem" "$work/cert.pem"; rmdir "$work"' RETURN
  openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$work/key.pem"
  openssl req -new -key "$work/key.pem" -subj '/CN=Campus Events' -out "$work/request.pem"
  openssl ca -config "$config" -batch -notext -in "$work/request.pem" -out "$work/cert.pem"
  openssl verify -CAfile ca.crt -purpose sslserver -verify_ip 127.0.0.1 "$work/cert.pem"
  install -m 600 "$work/key.pem" gateway.key
  install -m 600 "$work/cert.pem" gateway.crt
}

# Secret содержит серверный сертификат и ключ для Caddy. Ключ CA
# остаётся на хосте, поскольку шлюзу достаточно его собственного ключа.
publish() {
  "$k" -n events-edge create secret tls gateway-tls     --key=gateway.key --cert=gateway.crt --dry-run=client -o yaml | "$k" apply -f -
}

case "${1:-}" in
  init)
    if [[ ! -s ca.crt && ! -e ca.key ]]; then
      openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out ca.key
      openssl req -new -x509 -sha256 -key ca.key -days 365 -subj '/CN=Campus Events Lab CA' \
        -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' \
        -addext 'keyUsage=critical,keyCertSign,cRLSign' -out ca.crt
      touch index.txt
      printf '1000\n' > serial
      printf '1000\n' > crlnumber
    fi
    [[ -s gateway.crt && -s gateway.key ]] || issue
    publish
    ;;
  # Перевыпуск оставляет прежний сертификат в журнале выдачи.
  # Перезапуск Caddy заставляет шлюз начать отдавать новую пару.
  rotate)
    issue
    publish
    "$k" -n events-edge rollout restart deployment/gateway
    "$k" -n events-edge rollout status deployment/gateway --timeout=90s
    ;;
  # Проверяем, что указан старый серийный номер. После отзыва
  # OpenSSL выпускает обновлённый список CRL для проверки сертификатов.
  revoke)
    serial_number=${2:-}
    [[ "$serial_number" =~ ^[0-9A-Fa-f]+$ ]] || exit 2
    serial_number=${serial_number^^}
    active=$(openssl x509 -in gateway.crt -noout -serial)
    if [[ "serial=$serial_number" == "$active" ]]; then
      printf 'Сначала выпустите и разверните замену активному сертификату.\n' >&2
      exit 1
    fi
    openssl ca -config "$config" -revoke "issued/$serial_number.pem" -crl_reason keyCompromise
    openssl ca -config "$config" -gencrl -out revoked.crl
    ;;
  *)
    printf 'Использование: %s init|rotate|revoke SERIAL\n' "$0" >&2
    exit 2
    ;;
esac
