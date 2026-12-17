# Точка входа HTTP API. Uvicorn запускает объект app, определённый ниже.
# Браузер обращается к /api через шлюз. Фоновый worker обращается к /internal
# по внутренней сети кластера. PostgreSQL хранит источник истины для событий,
# записей и заданий. Redis ускоряет повторное чтение каталога.
import hmac
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event, Thread
from time import perf_counter
from typing import Annotated
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import Counter, Histogram
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints
from psycopg_pool import PoolTimeout
from redis import Redis
from redis.exceptions import RedisError

from . import auth
from .database import pool
from .metrics import serve_metrics
from .publisher import publish_pending

logger = logging.getLogger(__name__)

# Prometheus периодически забирает эти показатели с отдельного служебного порта.
# Гистограмма хранит распределение задержки, а счётчики накапливают число
# успешно сохранённых записей и CSV. Каждый процесс API ведёт свои метрики.
REQUEST_DURATION = Histogram(
    "campus_api_request_duration_seconds", "Duration of API requests", ("method", "route", "status"),
)
BOOKINGS = Counter("campus_bookings_total", "New registrations committed")
REPORTS = Counter("campus_reports_completed_total", "New CSV results committed")


# ASGI middleware окружает выполнение обработчика FastAPI. Мы пропускаем запрос,
# перехватываем момент отправки заголовков ответа и измеряем прошедшее время.
# Маркер 500 остаётся, если обработка прервалась до начала отправки ответа.
class APIMetrics:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return

        start = perf_counter()
        status = 500

        async def capture_status(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture_status)
        finally:
            # Keep the cardinality bounded even for unknown URLs and methods.
            # Учитываем шаблон маршрута вроде /api/events/{event_id}. Тогда тысяча разных
            # идентификаторов по-прежнему относится к одной серии метрик. Проверки
            # готовности и внутренние обращения worker исключены по префиксу /api/.
            route = getattr(scope.get("route"), "path", "unmatched")
            method = scope["method"]
            if method not in {"GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS"}:
                method = "other"
            REQUEST_DURATION.labels(method, route, status).observe(perf_counter() - start)

# Поколение каталога служит версией общего кэша у всех реплик API. Смена
# поколения переводит новые запросы на новый ключ, а старые ключи истекают
# по TTL. Если читатель записывает устаревший результат уже после изменения
# события, этот результат остаётся под ключом того поколения, с которого
# началось чтение.
CATALOG_GENERATION = "events:catalog:generation"
CATALOG_TTL = 20
EVENT_FIELDS = "id, title, description, starts_at, capacity"
# Подсчёт свободных мест использует только регистрации с cancelled_at IS NULL.
# LEFT JOIN оставляет в каталоге даже мероприятие, на которое ещё никто
# не записался. Время и ID делают сортировку предсказуемой при равных датах.
LIST_EVENTS = """
SELECT e.id, e.title, e.description, e.starts_at, e.capacity,
       e.capacity - count(r.id) AS available
FROM events e
LEFT JOIN registrations r ON r.event_id = e.id AND r.cancelled_at IS NULL
GROUP BY e.id
ORDER BY e.starts_at, e.id
"""

cache = Redis(host=os.environ["REDIS_HOST"], socket_connect_timeout=1, socket_timeout=1)


# Lifespan описывает, что FastAPI делает при старте и остановке процесса.
# Сначала открываем пул БД и применяем обновление схемы для авторизации.
# Затем запускаем поток публикации CSV и служебный HTTP-порт метрик.
@asynccontextmanager
async def lifespan(_application):
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("pika").setLevel(logging.WARNING)
    pool.open(wait=True, timeout=10)
    if auth.ENABLED and not auth.ORIGIN:
        raise RuntimeError("PUBLIC_ORIGIN is required for the secure profile")
    with pool.connection() as database:
        database.execute((Path(__file__).resolve().parents[1] / "db/002_auth.sql").read_text())
    stop = Event()
    publisher = Thread(target=publish_pending, args=(pool, stop), daemon=True)
    publisher.start()
    try:
        with serve_metrics():
            yield
    finally:
        # Просим поток публикации выйти, пока соединения ещё доступны. После ожидания
        # освобождаем ресурсы Redis и PostgreSQL. Незавершённое задание остаётся
        # в таблице заданий и может быть подобрано после перезапуска.
        stop.set()
        publisher.join(timeout=8)
        cache.close()
        pool.close()


app = FastAPI(title="Университетские мероприятия", lifespan=lifespan)
app.add_middleware(APIMetrics)
app.include_router(auth.router)


# При недоступной БД отдаём клиенту временную ошибку 503 с понятным текстом.
# В служебном журнале остаётся тип исключения для поиска причины.
@app.exception_handler(PoolTimeout)
@app.exception_handler(psycopg.OperationalError)
async def database_unavailable(_request, error):
    logger.warning("database_unavailable error=%s", type(error).__name__)
    return JSONResponse({"detail": "База данных временно недоступна"}, status_code=503)


# Pydantic проверяет входные данные до передачи в обработчик. AwareDatetime
# требует часовой пояс, чтобы момент события одинаково понимали браузер
# и PostgreSQL. Ограничения длины и вместимости дублируются в схеме БД.
class EventInput(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    description: str = Field(default="", max_length=1000)
    starts_at: AwareDatetime
    capacity: int = Field(ge=1, le=1000)


# request_key создаёт браузер. Повтор той же операции с тем же ключом помогает
# восстановить результат, если запись прошла, а ответ потерялся.
class RegistrationInput(BaseModel):
    attendee: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    request_key: UUID


class ReportResult(BaseModel):
    csv: str = Field(max_length=250_000)


# Вызываем после закрытия успешной транзакции. Иначе новый читатель мог бы
# перейти на свежее поколение до фиксации записи в БД и сохранить старые
# данные. Сбой Redis журналируется, а записи кэша имеют короткий TTL.
def invalidate_catalog():
    try:
        cache.incr(CATALOG_GENERATION)
    except RedisError:
        logger.warning("catalog_cache_invalidation_failed")


# FOR UPDATE блокирует строку события до конца транзакции. Все операции,
# меняющие число мест, используют тот же замок. При двух запросах на
# последнее место второй дождётся первого и пересчитает остаток.
def lock_event(database, event_id):
    event = database.execute(
        "SELECT capacity FROM events WHERE id = %s FOR UPDATE", (event_id,)
    ).fetchone()
    if event is None:
        raise HTTPException(404, "Мероприятие не найдено")
    return event


# Отмена ставит отметку времени и сохраняет строку. В расчёт вместимости
# попадают только записи, которые ещё действуют.
def active_count(database, event_id):
    return database.execute(
        "SELECT count(*) AS total FROM registrations WHERE event_id = %s AND cancelled_at IS NULL",
        (event_id,),
    ).fetchone()["total"]


# Внутренние маршруты требуют токен, который получает worker через Secret.
# compare_digest сравнивает токены без обычного раннего выхода при первом
# несовпадении. Сетевой доступ отдельно ограничен Kubernetes NetworkPolicy.
def worker_only(x_worker_token: Annotated[str, Header()] = ""):
    expected = os.environ["WORKER_TOKEN"]
    if not hmac.compare_digest(x_worker_token.encode(), expected.encode()):
        raise HTTPException(403, "Доступ только для worker")


# Проверочный ответ показывает, что HTTP-процесс запущен. Readiness ниже
# проверяет также короткий запрос к БД. HAProxy учитывает именно
# readiness, когда выбирает реплику для запросов приложения.
@app.get("/api/hello", response_class=PlainTextResponse)
def hello():
    return "hello-world"


@app.get("/health/ready")
def readiness():
    with pool.connection() as database:
        database.execute("SELECT 1")
    return {"status": "ready"}


# Cache-aside означает, что API сам решает, когда брать результат из Redis
# и когда читать PostgreSQL. X-Cache помогает увидеть этот выбор при показе
# и в проверках. HIT берётся из кэша, MISS заполняет его, BYPASS обращается
# к базе без кэша или при ошибке Redis.
@app.get("/api/events")
def list_events(response: Response):
    key = None
    try:
        generation = cache.get(CATALOG_GENERATION) or b"0"
        key = b"events:catalog:" + generation
        cached = cache.get(key)
        if cached is not None:
            return Response(cached, media_type="application/json", headers={"X-Cache": "HIT"})
    except RedisError:
        logger.warning("catalog_cache_read_failed")
        key = None

    with pool.connection() as database:
        events = database.execute(LIST_EVENTS).fetchall()
    # Конвертируем время в ISO-строку до записи в Redis. Иначе ответ из кэша
    # мог бы иметь другой формат, чем ответ, сериализованный FastAPI.
    for event in events:
        event["starts_at"] = event["starts_at"].isoformat()
    response.headers["X-Cache"] = "BYPASS"
    if key is not None:
        try:
            cache.set(key, json.dumps(events, ensure_ascii=False), ex=CATALOG_TTL)
            response.headers["X-Cache"] = "MISS"
        except RedisError:
            logger.warning("catalog_cache_write_failed")
    return events


# Создание, изменение и удаление относятся к правам организатора и админа
# в защищённом профиле. Параметры передаются драйверу отдельно от SQL,
# а RETURNING формирует ответ из фактически сохранённой строки.
@app.post("/api/events", status_code=201, dependencies=[Depends(auth.require_organizer)])
def create_event(data: EventInput):
    with pool.connection() as database:
        event = database.execute(
            f"""INSERT INTO events (title, description, starts_at, capacity)
                VALUES (%s, %s, %s, %s) RETURNING {EVENT_FIELDS}""",
            (data.title, data.description, data.starts_at, data.capacity),
        ).fetchone()
    invalidate_catalog()
    return event


@app.put("/api/events/{event_id}", dependencies=[Depends(auth.require_organizer)])
def update_event(event_id: int, data: EventInput):
    with pool.connection() as database:
        lock_event(database, event_id)
        # Меняем вместимость под той же блокировкой, что используется при записи.
        # Так уменьшение лимита не оставит уже принятых участников без места.
        if data.capacity < active_count(database, event_id):
            raise HTTPException(409, "Вместимость меньше числа действующих записей")
        event = database.execute(
            f"""UPDATE events SET title = %s, description = %s, starts_at = %s, capacity = %s
                WHERE id = %s RETURNING {EVENT_FIELDS}""",
            (data.title, data.description, data.starts_at, data.capacity, event_id),
        ).fetchone()
    invalidate_catalog()
    return event


@app.delete("/api/events/{event_id}", status_code=204, response_class=Response, dependencies=[Depends(auth.require_organizer)])
def delete_event(event_id: int):
    with pool.connection() as database:
        lock_event(database, event_id)
        # С действующими участниками удаление запрещено. После их отмены PostgreSQL
        # каскадно уберёт связанные регистрации и CSV-задания этого события.
        if active_count(database, event_id):
            raise HTTPException(409, "Отмените действующие записи перед удалением")
        database.execute("DELETE FROM events WHERE id = %s", (event_id,))
    invalidate_catalog()


# Порядок шагов здесь влияет на корректность. Сначала сериализуем операции по
# событию и ищем повтор уже принятого запроса. Потом проверяем дубль
# участника и остаток мест. Только после этого добавляем запись.
@app.post("/api/events/{event_id}/registrations", status_code=201)
def register(event_id: int, data: RegistrationInput, response: Response, user=Depends(auth.require_user)):
    user_id = user["id"] if user else None
    attendee_key = data.attendee.casefold()
    with pool.connection() as database:
        event = lock_event(database, event_id)
        existing = database.execute(
            """SELECT id, attendee_key, user_id FROM registrations
               WHERE event_id = %s AND request_key = %s""",
            (event_id, data.request_key),
        ).fetchone()
        # При повторе того же запроса возвращаем прежний ID и статус 200. Если
        # клиент пытается использовать тот же ключ для другого участника или
        # пользователя, возвращаем конфликт. Метрика новых записей увеличивается
        # только после новой фиксации транзакции.
        if existing:
            if existing["attendee_key"] != attendee_key or existing["user_id"] != user_id:
                raise HTTPException(409, "Ключ запроса уже использован для другого участника")
            response.status_code = 200
            return {"id": existing["id"]}

        if database.execute(
            """SELECT 1 FROM registrations
               WHERE event_id = %s AND (attendee_key = %s OR user_id = %s) AND cancelled_at IS NULL""",
            (event_id, attendee_key, user_id),
        ).fetchone():
            raise HTTPException(409, "Участник уже записан")
        if active_count(database, event_id) >= event["capacity"]:
            raise HTTPException(409, "Свободных мест нет")
        registration = database.execute(
            """INSERT INTO registrations (event_id, request_key, attendee, attendee_key, user_id)
               VALUES (%s, %s, %s, %s, %s) RETURNING id""",
            (event_id, data.request_key, data.attendee, attendee_key, user_id),
        ).fetchone()
    BOOKINGS.inc()
    invalidate_catalog()
    return registration


# Студент может отменить свою запись. Организатор и админ могут отменять
# чужие записи. Условие проверяется внутри UPDATE, а coalesce сохраняет
# первый момент отмены при повторном запросе.
@app.delete("/api/events/{event_id}/registrations/{registration_id}", status_code=204, response_class=Response)
def cancel_registration(event_id: int, registration_id: UUID, user=Depends(auth.require_user)):
    user_id = user["id"] if user else None
    can_cancel_any = user is None or user["role"] != "student"
    with pool.connection() as database:
        lock_event(database, event_id)
        row = database.execute(
            """UPDATE registrations SET cancelled_at = coalesce(cancelled_at, now())
               WHERE id = %s AND event_id = %s AND (%s OR user_id = %s) RETURNING id""",
            (registration_id, event_id, can_cancel_any, user_id),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Запись не найдена")
    invalidate_catalog()


# Заказ CSV возвращает 202 Accepted после сохранения задания в PostgreSQL.
# Это подтверждение приёма. Поток в publisher.py позже отправит задание
# в RabbitMQ, а worker.py сформирует содержимое отчёта.
@app.post("/api/events/{event_id}/reports", status_code=202, dependencies=[Depends(auth.require_organizer)])
def request_report(event_id: int):
    with pool.connection() as database:
        lock_event(database, event_id)
        return database.execute(
            "INSERT INTO report_jobs (event_id) VALUES (%s) RETURNING id, created_at", (event_id,)
        ).fetchone()


def get_job(database, job_id):
    job = database.execute(
        """SELECT event_id, created_at, published_at, completed_at, result_csv
           FROM report_jobs WHERE id = %s""", (job_id,)
    ).fetchone()
    if job is None:
        raise HTTPException(404, "Отчёт не найден")
    return job


# Пока опубликованное задание не завершено, интерфейс показывает очередь.
# Если публикации ещё не было, она ожидается. Время заказа и завершения
# нужно, чтобы различать повторные выгрузки одного мероприятия.
@app.get("/api/reports/{job_id}", dependencies=[Depends(auth.require_organizer)])
def report_status(job_id: UUID):
    with pool.connection() as database:
        job = get_job(database, job_id)
    state = "ready" if job["completed_at"] else "queued" if job["published_at"] else "pending"
    return {
        "id": job_id,
        "state": state,
        "created_at": job["created_at"],
        "completed_at": job["completed_at"],
    }


# CSV скачивается отдельным запросом. Content-Disposition предлагает браузеру
# имя файла, а проверки роли действуют для статуса и для скачивания.
@app.get("/api/reports/{job_id}/csv", dependencies=[Depends(auth.require_organizer)])
def download_report(job_id: UUID):
    with pool.connection() as database:
        job = get_job(database, job_id)
    if job["result_csv"] is None:
        raise HTTPException(409, "Отчёт ещё готовится")
    return Response(
        job["result_csv"],
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="registrations-{job_id}.csv"'},
    )


# Worker запрашивает действующие записи на момент обработки. Если задание
# уже завершено, API возвращает только признак готовности. Это позволяет
# подтверждать повторно доставленное сообщение без второй выгрузки.
@app.get("/internal/reports/{job_id}", dependencies=[Depends(worker_only)])
def report_input(job_id: UUID):
    with pool.connection() as database:
        job = get_job(database, job_id)
        if job["completed_at"]:
            return {"completed": True}
        rows = database.execute(
            """SELECT attendee, created_at FROM registrations
               WHERE event_id = %s AND cancelled_at IS NULL ORDER BY created_at, id""",
            (job["event_id"],),
        ).fetchall()
    return {"completed": False, "registrations": rows}


# Worker передаёт готовый CSV обратно API. Внутренний токен проверяется
# до записи результата.
@app.put(
    "/internal/reports/{job_id}",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(worker_only)],
)
def store_report(job_id: UUID, data: ReportResult):
    with pool.connection() as database:
        # Условие completed_at IS NULL делает результат однократным даже тогда, когда
        # два обработчика получили одно и то же задание.
        completed = database.execute(
            """UPDATE report_jobs SET result_csv = %s, completed_at = now()
               WHERE id = %s AND completed_at IS NULL RETURNING id""",
            (data.csv, job_id),
        ).fetchone()
        if completed is None:
            get_job(database, job_id)
    if completed is not None:
        REPORTS.inc()
