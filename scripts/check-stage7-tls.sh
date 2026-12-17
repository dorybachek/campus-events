#!/usr/bin/env bash
# Проверка жизненного цикла сертификата на учебном стенде. Сравнивает
# фактический сертификат HTTPS-входа с только что выпущенным, затем
# проверяет новый и отозванный сертификаты через локальную CA и CRL.
set -euo pipefail
cd "$(dirname "$0")/.."
pki=.lab/pki
old=$(openssl x509 -in "$pki/gateway.crt" -noout -serial | cut -d= -f2)
scripts/lab-pki.sh rotate
curl --fail --silent --show-error --retry-all-errors --retry 8 --retry-delay 1 --max-time 7 \
  --cacert "$pki/ca.crt" https://127.0.0.1:8092/api/hello
printf '\n'
# Проверяем сертификат, который шлюз реально предъявляет при соединении,
# отдельно от локальной копии файла. Потом сравниваем серийные номера.
live_serial=$(openssl s_client -connect 127.0.0.1:8092 -verify_ip 127.0.0.1 \
  -CAfile "$pki/ca.crt" -verify_return_error < /dev/null 2>/dev/null | openssl x509 -noout -serial)
new=$(openssl x509 -in "$pki/gateway.crt" -noout -serial | cut -d= -f2)
[[ "$live_serial" == "serial=$new" && "$new" != "$old" ]]
scripts/lab-pki.sh revoke "$old"
openssl verify -CAfile "$pki/ca.crt" -CRLfile "$pki/revoked.crl" -crl_check "$pki/gateway.crt"
if outcome=$(openssl verify -CAfile "$pki/ca.crt" -CRLfile "$pki/revoked.crl" -crl_check "$pki/issued/$old.pem" 2>&1); then
  printf 'Прежний сертификат неожиданно прошёл проверку CRL.\n' >&2
  exit 1
fi
[[ "$outcome" == *'certificate revoked'* ]]
printf '7.3: шлюз предъявляет сертификат %s, CRL отклоняет прежний сертификат %s.\n' "$new" "$old"
