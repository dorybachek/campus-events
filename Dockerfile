# Один образ для двух процессов: API и worker. Команда запуска
# выбирается в Docker Compose и Kubernetes. Установка библиотек
# находится перед COPY приложения для переиспользования слоя сборки.
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Процессы выполняются от отдельного непривилегированного пользователя.
# SQL миграции авторизации остаются в образе, чтобы API мог применить
# их при запуске.
RUN useradd --no-create-home --uid 10001 events
COPY app ./app
COPY db/002_auth.sql ./db/002_auth.sql
USER events
