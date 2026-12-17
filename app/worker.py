# Worker выполняет длительную работу отдельно от HTTP-запроса. RabbitMQ
# доставляет ID задания. Worker запрашивает данные у внутреннего API,
# формирует CSV и отправляет результат на сохранение обратно в API.
import csv
import io
import json
import logging
import os
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

import pika
from prometheus_client import Counter

from . import broker
from .metrics import serve_metrics
from .publisher import close

logger = logging.getLogger(__name__)
# У счётчика конечное число исходов. Создаём серии заранее с нулевыми
# значениями, чтобы график в Grafana отображался до первой выгрузки.
REPORT_MESSAGES = Counter(
    "campus_worker_report_messages_total", "CSV messages settled by the worker", ("result",),
)
for result in ("acknowledged", "retried", "rejected"):
    REPORT_MESSAGES.labels(result)


# GET получает исходные данные или признак готовности. PUT передаёт CSV.
# Токен из Kubernetes Secret подтверждает, что этот запрос делает worker.
def request(job_id, data=None):
    headers = {"X-Worker-Token": os.environ["WORKER_TOKEN"]}
    if data is not None:
        headers["Content-Type"] = "application/json"
    endpoint = Request(
        f'{os.environ["API_URL"]}/internal/reports/{job_id}',
        method="GET" if data is None else "PUT",
        data=data,
        headers=headers,
    )
    with urlopen(endpoint, timeout=5) as response:
        body = response.read()
    return json.loads(body) if body else None


# Стандартный csv.writer правильно экранирует разделители и кавычки.
# Апостроф перед потенциальной формулой заставляет таблицы воспринимать
# имя участника как текст при открытии файла.
def make_csv(registrations):
    result = io.StringIO(newline="")
    writer = csv.writer(result)
    writer.writerow(["Участник", "Время регистрации"])
    for row in registrations:
        attendee = row["attendee"]
        if attendee.lstrip().startswith(("=", "+", "-", "@")):
            attendee = "'" + attendee
        writer.writerow([attendee, row["created_at"]])
    return result.getvalue()


# Сначала проверяем формат сообщения. Неисправимый мусор отклоняем, временный
# сетевой сбой возвращаем в очередь. Подтверждение RabbitMQ отправляем
# после сохранения CSV или когда задача уже завершена либо удалена.
def handle(channel, method, _properties, body):
    try:
        job_id = UUID(json.loads(body)["job_id"])
    except (ValueError, KeyError, TypeError, AttributeError, UnicodeError):
        logger.warning("report_invalid_message")
        channel.basic_reject(method.delivery_tag, requeue=False)
        REPORT_MESSAGES.labels("rejected").inc()
        return

    try:
        source = request(job_id)
        if not source["completed"]:
            payload = json.dumps({"csv": make_csv(source["registrations"])}).encode()
            request(job_id, payload)
            logger.info("report_completed job_id=%s", job_id)
    # 404 означает, что соответствующую задачу уже удалили. Возвращать её
    # на повтор бессмысленно. При прочих ошибках worker даёт очереди
    # возможность доставить задачу ещё раз.
    except HTTPError as error:
        if error.code != 404:
            logger.warning("report_http_error job_id=%s status=%s", job_id, error.code)
            sleep(2)
            channel.basic_nack(method.delivery_tag, requeue=True)
            REPORT_MESSAGES.labels("retried").inc()
            return
        logger.info("report_removed job_id=%s", job_id)
    except (URLError, TimeoutError):
        logger.warning("report_api_unavailable job_id=%s", job_id)
        sleep(2)
        channel.basic_nack(method.delivery_tag, requeue=True)
        REPORT_MESSAGES.labels("retried").inc()
        return
    channel.basic_ack(method.delivery_tag)
    REPORT_MESSAGES.labels("acknowledged").inc()


def main():
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("pika").setLevel(logging.WARNING)
    while True:
        connection = None
        try:
            connection = broker.connect()
            channel = connection.channel()
            broker.declare(channel)
            # Берём по одному неподтверждённому сообщению, чтобы worker не держал пачку
            # ещё не обработанных задач. При обрыве соединения основной цикл
            # заново подключается к брокеру и продолжает обработку.
            channel.basic_qos(prefetch_count=1)
            channel.basic_consume(broker.QUEUE, on_message_callback=handle)
            logger.info("report_consumer_ready")
            channel.start_consuming()
        except (pika.exceptions.AMQPError, OSError):
            logger.warning("report_broker_unavailable")
            sleep(2)
        finally:
            close(connection)


if __name__ == "__main__":
    with serve_metrics():
        main()
