-- Миграция добавляет аккаунты и сеансы к исходной схеме. Она вызывается
-- при запуске каждой реплики API, поэтому операции повторяемы.
BEGIN;
SET LOCAL ROLE events;
-- Все процессы берут один транзакционный замок. Пока одна реплика меняет
-- схему, остальные ждут. При COMMIT или откате замок освобождается.
SELECT pg_advisory_xact_lock(772472);

-- Для входа нужны соль и хеш пароля. Ограничение роли оставляет только
-- три известных значения. Интерфейс административного назначения
-- разрешает менять лишь роли студента и организатора.
CREATE TABLE IF NOT EXISTS users (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    username text NOT NULL UNIQUE CHECK (username ~ '^[a-z0-9][a-z0-9_.-]{2,39}$'),
    password_salt bytea NOT NULL CHECK (length(password_salt) = 16),
    password_hash bytea NOT NULL CHECK (length(password_hash) = 32),
    role text NOT NULL CHECK (role IN ('student', 'organizer', 'admin'))
);

-- Сеанс хранится по хешу токена и действует до expires_at. Удаление
-- пользователя каскадно удаляет его сеансы. Индекс ускоряет очистку
-- уже истёкших записей при последующих входах.
CREATE TABLE IF NOT EXISTS sessions (
    token_hash bytea PRIMARY KEY CHECK (length(token_hash) = 32),
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions (expires_at);

-- Старые записи раннего учебного профиля могут остаться без пользователя.
-- Для связанных записей частичный уникальный индекс дополнительно
-- ограничивает одну действующую запись на событие для каждой учётки.
ALTER TABLE registrations
    ADD COLUMN IF NOT EXISTS user_id uuid REFERENCES users(id);
CREATE UNIQUE INDEX IF NOT EXISTS registrations_active_user
    ON registrations (event_id, user_id)
    WHERE cancelled_at IS NULL AND user_id IS NOT NULL;

COMMIT;
