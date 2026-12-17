#!/usr/bin/env bash
# Включает вход и проверку ролей в API, создаёт администратора и
# переключает публичный вход на TLS. Учётка и локальная CA сохраняются
# между прогонами, чтобы стенд можно было запустить после выключения.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
k=scripts/lab-kubectl.sh
docker build -t university-events-app:stage7 .
docker build -t university-events-frontend:stage7 frontend
scripts/lab-import.sh university-events-app:stage7 university-events-frontend:stage7
scripts/lab-pki.sh init
"$k" -n events-app patch deployment api --type=strategic -p \
  '{"spec":{"template":{"spec":{"containers":[{"name":"api","image":"university-events-app:stage7","env":[{"name":"SECURE_PROFILE","value":"1"},{"name":"PUBLIC_ORIGIN","value":"https://127.0.0.1:8092"}]}]}}}}'
"$k" -n events-edge set image deployment/frontend nginx=university-events-frontend:stage7
"$k" -n events-app rollout status deployment/api --timeout=120s
"$k" -n events-edge rollout status deployment/frontend --timeout=120s

# Пароль хранится локально с ограниченными правами. Передаём его в
# Python-процесс внутри пода через stdin. Инициализация проверяет,
# подходит ли он уже существующей учётке, при повторном запуске.
if [[ ! -s .lab/admin-password ]]; then
  openssl rand -hex 24 > .lab/admin-password
fi
"$k" -n events-app exec -i deployment/api -- python -m app.auth < .lab/admin-password
scripts/deploy-gateway.sh 7
curl --fail --silent --show-error --retry-all-errors --retry 8 --retry-delay 1 --max-time 7 \
  --cacert .lab/pki/ca.crt https://127.0.0.1:8092/api/hello
printf '\n'
