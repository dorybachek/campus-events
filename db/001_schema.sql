-- Эта миграция выполняется один раз при создании пустой прикладной БД.
-- Все таблицы и начальные данные появляются одной транзакцией.
-- SET LOCAL ROLE назначает владельцем объектов роль приложения events.
BEGIN;
SET LOCAL ROLE events;

-- Событие хранит начало с часовым поясом и вместимость. CHECK ограничивает
-- значения на уровне базы, даже если вызов сделан в обход форм браузера.
CREATE TABLE events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title text NOT NULL CHECK (char_length(title) BETWEEN 1 AND 120),
    description text NOT NULL CHECK (char_length(description) <= 1000),
    starts_at timestamptz NOT NULL,
    capacity integer NOT NULL CHECK (capacity BETWEEN 1 AND 1000)
);

-- Запись относится к одному событию. request_key уникален внутри события
-- и связывает повторный сетевой запрос с прежним результатом.
-- cancelled_at хранит отмену, поэтому строка остаётся для истории.
CREATE TABLE registrations (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id bigint NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    request_key uuid NOT NULL,
    attendee text NOT NULL CHECK (char_length(attendee) BETWEEN 1 AND 80),
    attendee_key text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    cancelled_at timestamptz,
    UNIQUE (event_id, request_key)
);

-- Частичный индекс учитывает только действующие записи. Одно нормализованное
-- имя может быть записано на событие один раз, но после отмены его можно
-- зарегистрировать снова.
CREATE UNIQUE INDEX registrations_active_attendee
    ON registrations (event_id, attendee_key) WHERE cancelled_at IS NULL;

-- Здесь хранятся заказ CSV, отметка о публикации RabbitMQ и результат worker.
-- completed_at и result_csv должны появляться вместе. Внешний ключ
-- удаляет отчёты вместе с удалённым мероприятием.
CREATE TABLE report_jobs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id bigint NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    completed_at timestamptz,
    result_csv text,
    CHECK ((completed_at IS NULL) = (result_csv IS NULL))
);

-- Индекс ускоряет поиск старейшего ещё не опубликованного задания.
CREATE INDEX report_jobs_unpublished ON report_jobs (created_at) WHERE published_at IS NULL;

-- Учебные события стартуют через несколько дней от инициализации. Новый
-- кластер сразу показывает заполненный каталог с ближайшими датами.
INSERT INTO events (title, description, starts_at, capacity) VALUES
    ('Вечер настольных игр', 'Открытая встреча студенческого клуба. Играем в командах.', date_trunc('day', now()) + interval '7 days 15 hours', 24),
    ('Экскурсия по лабораториям', 'Знакомство с исследовательскими проектами и оборудованием кампуса.', date_trunc('day', now()) + interval '10 days 12 hours', 8),
    ('Встреча волонтёров', 'Обсуждаем задачи на следующий университетский фестиваль.', date_trunc('day', now()) + interval '14 days 14 hours', 50);

COMMIT;
