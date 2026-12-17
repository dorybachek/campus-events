"""Read local credentials and prepare the student account used in the lab."""

from contextlib import closing
from http.client import HTTPException, HTTPSConnection
import json
import os
import secrets
import ssl
import sys
from time import monotonic, sleep
from urllib.parse import urlsplit

from stage10_credentials import ROOT, read_credentials


# Короткие имена команд указывают на локальные файлы активного стенда.
# Основные учётки и Grafana хранятся отдельно, а журнальные системы
# используют ключи из общего файла stage10/credentials.json.
LAB = ROOT / ".lab"
FILES = {
    "main-admin": LAB / "admin-password",
    "main-user": LAB / "user-password",
    "grafana": LAB / "grafana-password",
}
JOURNAL_KEYS = {
    "graylog": "GRAYLOG_PASSWORD",
    "elk": "ELASTIC_PASSWORD",
    "splunk": "SPLUNK_PASSWORD",
}


# Только читает уже созданный пароль. Вывод выполняется по явной команде
# get-password, поэтому остальные сценарии случайно его не печатают.
def read_password(account):
    try:
        if account in FILES:
            value = FILES[account].read_text().rstrip("\r\n")
        else:
            value = read_credentials()[JOURNAL_KEYS[account]]
    except (OSError, KeyError, ValueError) as error:
        raise RuntimeError(f"Пароль для {account} недоступен. Проверьте, что стенд настроен.") from error
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"В файле нет пароля для {account}.")
    return value


# Служебный клиент для подготовки user на собственном HTTPS-входе.
# Проверяет сертификат по локальной CA и учитывает ограничение WAF,
# поскольку запросы проходят обычный путь приложения.
def request(origin, path, method, *, body=None, cookie=None, expected):
    endpoint = urlsplit(origin)
    tls = ssl.create_default_context(cafile=LAB / "pki" / "ca.crt")
    headers = {"Origin": origin}
    if cookie:
        headers["Cookie"] = cookie
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body)
    deadline = monotonic() + 65
    while True:
        with closing(HTTPSConnection(endpoint.hostname, endpoint.port, context=tls, timeout=10)) as connection:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            response.read()
            if response.status in expected:
                return response.status, response.headers
        if response.status == 429 and monotonic() < deadline:
            sleep(5)
            continue
        raise RuntimeError(f"Приложение ответило HTTP {response.status} на {method} {path}.")


def login(origin, username, password):
    _, headers = request(
        origin, "/api/session", "POST",
        body={"username": username, "password": password}, expected=(200,),
    )
    cookie = headers.get("Set-Cookie", "").split(";", 1)[0]
    if not cookie.startswith("__Host-events_session="):
        raise RuntimeError("Приложение не выдало сеанс после входа.")
    return cookie


def logout(origin, cookie):
    try:
        request(origin, "/api/session", "DELETE", cookie=cookie, expected=(204,))
    except (RuntimeError, OSError, HTTPException):
        print("Не удалось завершить временный сеанс проверки.", file=sys.stderr)


# Создаём штатного студента через административный API. Случайный пароль
# сначала кладём в закрытый временный файл. После подтверждения
# создания этот же файл становится постоянным паролем main-user.
def provision_user(origin):
    password_file = FILES["main-user"]
    pending = password_file.with_suffix(".pending")
    if password_file.exists():
        password = read_password("main-user")
    else:
        if not pending.exists():
            fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as output:
                output.write(secrets.token_hex(24) + "\n")
        password = pending.read_text().rstrip("\r\n")

    administrator = login(origin, "admin", read_password("main-admin"))
    try:
        status, _ = request(
            origin, "/api/admin/users", "POST", cookie=administrator,
            body={"username": "user", "password": password, "role": "student"},
            expected=(201, 409),
        )
        # На повторной установке user уже может существовать. Проверяем имеющийся
        # локальный пароль обычным входом. Чужую учётку и её пароль сохраняем.
        if status == 409:
            try:
                student = login(origin, "user", password)
            except RuntimeError as error:
                raise RuntimeError(f"Учётка user уже существует. Не удалось подтвердить локальный пароль. {error}") from error
            logout(origin, student)
        if not password_file.exists():
            pending.replace(password_file)
        print("Учётка user готова.")
    finally:
        logout(origin, administrator)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "provision-user":
            provision_user(sys.argv[2])
        else:
            print(read_password(sys.argv[1]))
    except (RuntimeError, OSError, HTTPException) as error:
        sys.exit(str(error))
