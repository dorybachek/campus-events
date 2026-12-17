# Общее подключение к RabbitMQ. Один код объявления очереди используется
# потоком публикации и worker, поэтому параметры очереди у них совпадают.
import os

import pika

QUEUE = "event-reports"


# Пароль и логин поступают через окружение контейнера. Heartbeat помогает
# обнаружить разрыв связи. Таймауты ограничивают ожидание подключения
# и зависшего брокера, после чего вызывающая сторона может переподключиться.
def connect():
    return pika.BlockingConnection(
        pika.ConnectionParameters(
            host=os.environ["RABBITMQ_HOST"],
            credentials=pika.PlainCredentials(
                os.environ["RABBITMQ_USER"], os.environ["RABBITMQ_PASSWORD"]
            ),
            heartbeat=30,
            socket_timeout=3,
            stack_timeout=5,
            blocked_connection_timeout=5,
        )
    )


# durable сохраняет определение очереди после перезапуска. Quorum queue
# хранит реплики на доступных узлах RabbitMQ и выбирает лидера.
# Долговечное сообщение также требует delivery_mode=2 при публикации.
def declare(channel):
    channel.queue_declare(
        queue=QUEUE, durable=True, arguments={"x-queue-type": "quorum"}
    )
