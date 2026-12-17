#!/usr/bin/env bash
# Дополняет одиночные экземпляры этапа 4 репликацией. CloudNativePG
# управляет тремя экземплярами PostgreSQL и настройками синхронной записи.
# Оператор RabbitMQ увеличивает брокер до трёх реплик для quorum-очереди.
set -euo pipefail
cd "$(dirname "$0")/.."
k=scripts/lab-kubectl.sh
"$k" -n events-data patch cluster/events-pg --type=merge \
  -p '{"spec":{"instances":3,"postgresql":{"synchronous":{"method":"any","number":1,"dataDurability":"required","failoverQuorum":true}}}}'
"$k" -n events-data patch rabbitmqcluster/rabbitmq --type=merge -p '{"spec":{"replicas":3}}'
"$k" -n events-data wait cluster/events-pg --for=jsonpath='{.status.readyInstances}'=3 --timeout=360s
"$k" -n events-data wait cluster/events-pg --for=condition=Ready --timeout=180s
"$k" -n events-data wait statefulset/rabbitmq-server --for=jsonpath='{.status.readyReplicas}'=3 --timeout=360s
"$k" -n events-data exec rabbitmq-server-0 -c rabbitmq -- rabbitmqctl -q -t 6 list_queues name type leader members online --formatter json
