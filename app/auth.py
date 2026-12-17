# Вход в приложение и проверка прав. Здесь различаются две операции.
# Аутентификация определяет, кто обращается к API. Авторизация определяет,
# разрешено ли этому пользователю выполнять конкретное действие.
import hashlib
import hmac
import logging
import os
import secrets
import sys
from threading import BoundedSemaphore
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, StringConstraints

from .database import pool

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")
# Этапы Docker Compose используют ранний учебный режим. Итоговый Kubernetes
# включает Secure Profile, в котором операции записи требуют входа.
# PUBLIC_ORIGIN задаёт адрес, с которого браузеру разрешено менять данные.
ENABLED = os.environ.get("SECURE_PROFILE") == "1"
ORIGIN = os.environ.get("PUBLIC_ORIGIN")
COOKIE = "__Host-events_session"
# Сеанс ограничен восемью часами. Хеширование scrypt намеренно требует
# вычислений и памяти. Семафор ограничивает параллельную работу двух
# хеширований на один процесс API, чтобы не исчерпать ресурсы пода.
SESSION_SECONDS = 8 * 3600
HASH_SLOTS = BoundedSemaphore(2)

# Имя пользователя нормализуется к нижнему регистру. Роли student и organizer
# можно назначать через интерфейс. Администратор создаётся отдельно
# при подготовке стенда и не входит в список назначаемых ролей.
Username = Annotated[str, StringConstraints(
    strip_whitespace=True, to_lower=True, min_length=3, max_length=40,
    pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]+$",
)]


class Login(BaseModel):
    username: Username
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class RoleInput(BaseModel):
    role: Literal["student", "organizer"]


class UserInput(RoleInput):
    username: Username
    password: Annotated[str, StringConstraints(min_length=12, max_length=128)]


# Соль случайна для каждой учётки. Даже одинаковые пароли дают разные хеши.
# Открытый пароль и соль передаются функции scrypt при проверке входа.
# В таблице users остаются соль и хеш, а не исходная строка пароля.
def password_hash(password, salt):
    if not HASH_SLOTS.acquire(timeout=1):
        raise HTTPException(503, "Повторите вход через несколько секунд")
    try:
        return hashlib.scrypt(
            password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64 * 1024**2, dklen=32,
        )
    finally:
        HASH_SLOTS.release()


# В cookie находится случайный токен сеанса. PostgreSQL хранит только его
# SHA-256. Ограничение формата отбрасывает пустые и явно неправильные
# значения до обращения к базе.
def session_hash(request):
    token = request.cookies.get(COOKIE, "")
    if 40 <= len(token) <= 64 and token.isascii():
        return hashlib.sha256(token.encode()).digest()
    return None


# По хешу находим текущий, ещё не истёкший сеанс и актуальную роль из users.
# Поэтому изменение роли администратором влияет и на уже открытый сеанс.
def current_user(request: Request):
    if not ENABLED:
        return None
    key = session_hash(request)
    if key is None:
        return None
    with pool.connection() as database:
        return database.execute(
            """SELECT u.id, u.username, u.role FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token_hash = %s AND s.expires_at > now()""", (key,),
        ).fetchone()


# Для запросов изменения сравниваем браузерный Origin с адресом приложения.
# Ограничение дополняет параметры cookie и не даёт обычной форме на другом
# сайте отправлять действия от имени пользователя напрямую.
def same_origin(request: Request):
    if ENABLED and request.method not in ("GET", "HEAD") and request.headers.get("origin") != ORIGIN:
        raise HTTPException(403, "Запрос должен исходить со страницы приложения")


# FastAPI сначала вычисляет Depends, затем запускает обработчик. Базовая
# зависимость проверяет вход и Origin. Две следующие зависимости добавляют
# проверку конкретных ролей. Правило действует и при вызове API без UI.
def require_user(request: Request, user=Depends(current_user)):
    if not ENABLED:
        return None
    if user is None:
        raise HTTPException(401, "Войдите в аккаунт")
    same_origin(request)
    return user


def require_organizer(user=Depends(require_user)):
    if user is not None and user["role"] not in ("organizer", "admin"):
        logger.info("authorization_denied permission=manage_events user_id=%s", user["id"])
        raise HTTPException(403, "Нужна роль организатора")
    return user


def require_admin(user=Depends(require_user)):
    if not ENABLED:
        raise HTTPException(404, "Раздел недоступен")
    if user["role"] != "admin":
        logger.info("authorization_denied permission=manage_users user_id=%s", user["id"])
        raise HTTPException(403, "Нужна роль администратора")
    return user


# Браузер узнаёт, активна ли авторизация и есть ли действующий пользователь.
# Ответ помечен no-store, чтобы промежуточный кэш не хранил личные данные.
@router.get("/session")
def session(response: Response, user=Depends(current_user)):
    response.headers["Cache-Control"] = "no-store"
    return {"required": ENABLED, "user": user}


@router.post("/session", dependencies=[Depends(same_origin)])
def login(data: Login, request: Request, response: Response):
    if not ENABLED:
        raise HTTPException(404, "Вход недоступен")
    with pool.connection() as database:
        user = database.execute(
            "SELECT id, username, role, password_salt, password_hash FROM users WHERE username = %s",
            (data.username,),
        ).fetchone()
    # При неизвестном логине вычисляем хеш с заглушкой соли и отдаём ту же ошибку,
    # что при неверном пароле. Время работы меньше зависит от существования
    # логина, а текст ответа сохраняется одинаковым.
    digest = password_hash(data.password, user["password_salt"] if user else bytes(16))
    if user is None or not hmac.compare_digest(digest, user["password_hash"]):
        logger.info("login_failed")
        raise HTTPException(401, "Неверное имя пользователя или пароль")

    # Генерируем новый токен при каждом входе. Возвращаем браузеру cookie с Secure,
    # HttpOnly и SameSite=Strict. Secure требует HTTPS, HttpOnly ограничивает
    # доступ из JS, а SameSite ограничивает отправку с других сайтов.
    token = secrets.token_urlsafe(32)
    with pool.connection() as database:
        database.execute("DELETE FROM sessions WHERE expires_at <= now() OR token_hash = %s", (session_hash(request),))
        database.execute(
            "INSERT INTO sessions VALUES (%s, %s, now() + %s * interval '1 second')",
            (hashlib.sha256(token.encode()).digest(), user["id"], SESSION_SECONDS),
        )
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        COOKIE, token, max_age=SESSION_SECONDS, secure=True, httponly=True, samesite="strict", path="/",
    )
    logger.info("login_succeeded user_id=%s", user["id"])
    return {"id": user["id"], "username": user["username"], "role": user["role"]}


# Выход удаляет хеш сеанса на стороне сервера и просит браузер очистить cookie.
# Повтор выхода по уже удалённому сеансу остаётся безопасным.
@router.delete("/session", status_code=204, response_class=Response, dependencies=[Depends(same_origin)])
def logout(request: Request):
    if not ENABLED:
        raise HTTPException(404, "Выход недоступен")
    if key := session_hash(request):
        with pool.connection() as database:
            database.execute("DELETE FROM sessions WHERE token_hash = %s", (key,))
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
    return response


# Админский список содержит ID, логин и роль. Хеши паролей и сеансов в ответ
# не попадают. Право на маршрут проверяется до SQL-запроса.
@router.get("/admin/users", dependencies=[Depends(require_admin)])
def list_users(response: Response):
    response.headers["Cache-Control"] = "no-store"
    with pool.connection() as database:
        return database.execute("SELECT id, username, role FROM users ORDER BY username").fetchall()


# Пароль сначала превращается в хеш. Уникальное ограничение базы проверяет
# логин даже при двух одновременных запросах на создание пользователя.
@router.post("/admin/users", status_code=201)
def create_user(data: UserInput, actor=Depends(require_admin)):
    salt = secrets.token_bytes(16)
    digest = password_hash(data.password, salt)
    with pool.connection() as database:
        user = database.execute(
            """INSERT INTO users (username, password_salt, password_hash, role)
               VALUES (%s, %s, %s, %s) ON CONFLICT (username) DO NOTHING
               RETURNING id, username, role""", (data.username, salt, digest, data.role),
        ).fetchone()
        if user is None:
            raise HTTPException(409, "Имя пользователя занято")
    logger.info("user_created actor_id=%s user_id=%s role=%s", actor["id"], user["id"], data.role)
    return user


# Меняются роли только обычных пользователей. Текущий администратор защищён
# условием UPDATE, поэтому этим маршрутом нельзя случайно снять его права.
@router.put("/admin/users/{user_id}/role")
def update_role(user_id: UUID, data: RoleInput, actor=Depends(require_admin)):
    with pool.connection() as database:
        user = database.execute(
            """UPDATE users SET role=%s WHERE id=%s AND role <> 'admin'
               RETURNING id, username, role""", (data.role, user_id),
        ).fetchone()
        if user is None:
            raise HTTPException(404, "Пользователь с изменяемой ролью не найден")
    logger.info("user_role_updated actor_id=%s user_id=%s role=%s", actor["id"], user_id, data.role)
    return user


# Эта функция запускается при установке из deploy-stage7.sh. Пароль читается
# из stdin, поэтому ему не нужно попадать в аргументы команды и журналы.
# Повтор установки сверяет существующего администратора с локальным
# файлом и сохраняет его учётку.
def bootstrap_admin():
    password = sys.stdin.readline().rstrip("\r\n")
    if not 12 <= len(password) <= 128:
        raise SystemExit("Admin password must contain 12 to 128 characters")
    with psycopg.connect(connect_timeout=5) as database:
        salt = secrets.token_bytes(16)
        database.execute(
            """INSERT INTO users (username, password_salt, password_hash, role)
               VALUES ('admin', %s, %s, 'admin') ON CONFLICT (username) DO NOTHING""",
            (salt, password_hash(password, salt)),
        )
        admin = database.execute("SELECT role, password_salt, password_hash FROM users WHERE username='admin'").fetchone()
        if admin[0] != "admin" or not hmac.compare_digest(password_hash(password, admin[1]), admin[2]):
            raise SystemExit("The local password file does not match the existing administrator")
    print("Administrator is ready")


if __name__ == "__main__":
    bootstrap_admin()
