#!/usr/bin/env bash
# Produce fresh records from components that can be quiet between demo requests.
# Создаёт свежие диагностические записи на учебном стенде. PostgreSQL пишет
# сообщение, RabbitMQ регистрирует короткое соединение, Redis планирует
# сохранение, а сценарий метрик проводит запись и выгрузку через worker.
set -euo pipefail
cd "$(dirname "$0")/.."
k=scripts/lab-kubectl.sh
primary=$("$k" -n events-data get cluster.postgresql.cnpg.io events-pg -o jsonpath='{.status.currentPrimary}')
test -n "$primary"
"$k" -n events-data exec "$primary" -c postgres -- psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 \
  -c 'DO $$ BEGIN RAISE LOG $message$campus stage10: PostgreSQL log check$message$; END $$;'
"$k" -n events-app exec deploy/worker -- python -c 'from app.broker import connect; connection = connect(); connection.close()'
"$k" -n events-data exec deploy/redis -c redis -- redis-cli BGSAVE SCHEDULE
python3 -u scripts/check-stage9.py
