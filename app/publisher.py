# Фоновый издатель задач CSV. Таблица report_jobs здесь играет роль outbox,
# то есть надёжного списка сообщений на отправку. Заказ сохраняется
# в PostgreSQL до отправки в RabbitMQ, поэтому краткий сбой брокера
# не теряет уже принятое API задание.
import json
import logging

import pika
import psycopg
from psycopg_pool import PoolTimeout

from . import broker

logger = logging.getLogger(__name__)


def publish_pending(pool, stop):
    connection = None
    try:
        while not stop.is_set():
            try:
                if connection is None:
                    connection = broker.connect()
                    channel = connection.channel()
                    broker.declare(channel)
                    # Включаем подтверждения RabbitMQ. published_at можно установить только
                    # после того, как брокер подтвердит приём сообщения.
                    channel.confirm_delivery()

                # Service AMQP heartbeats even when the outbox is empty.
                connection.process_data_events(time_limit=0)
                with pool.connection() as database:
                    # Каждая реплика API может публиковать задачи. FOR UPDATE SKIP LOCKED позволяет
                    # взять свободную строку, пока другой процесс работает с уже захваченной.
                    # Блокировка остаётся в транзакции до записи отметки о публикации.
                    job = database.execute(
                        """SELECT id FROM report_jobs WHERE published_at IS NULL
                           ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED"""
                    ).fetchone()
                    if job:
                        job_id = str(job["id"])
                        channel.basic_publish(
                            exchange="",
                            routing_key=broker.QUEUE,
                            body=json.dumps({"job_id": job_id}),
                            properties=pika.BasicProperties(
                                content_type="application/json", delivery_mode=2, message_id=job_id
                            ),
                            mandatory=True,
                        )
                        # Отмечаем отправку после подтверждения. Если процесс остановится между
                        # подтверждением и фиксацией БД, одно задание может попасть в очередь
                        # повторно. Worker и API обрабатывают такой повтор без второй записи CSV.
                        database.execute(
                            "UPDATE report_jobs SET published_at = now() WHERE id = %s",
                            (job["id"],),
                        )
                        logger.info("report_published job_id=%s", job_id)
                    # A failed publish rolls back the lock and leaves the job pending.
                if not job:
                    stop.wait(0.5)
            # При сетевой ошибке закрываем потерянное подключение и даём брокеру время
            # восстановиться. При сбое БД ждём отдельно, сохраняя соединение с очередью
            # до следующего обращения.
            except (pika.exceptions.AMQPError, OSError):
                logger.warning("report_broker_unavailable", exc_info=True)
                close(connection)
                connection = None
                stop.wait(2)
            except (psycopg.Error, PoolTimeout):
                logger.warning("report_outbox_unavailable", exc_info=True)
                stop.wait(2)
    finally:
        close(connection)


def close(connection):
    if connection is not None and connection.is_open:
        try:
            connection.close()
        except (pika.exceptions.AMQPError, OSError):
            logger.debug("broker_close_failed", exc_info=True)
