# Этап 10. Мониторинг ИБ

Этап дополняет работающий Kubernetes-стенд этапов 1–9. Все команды выполняются из каталога проекта.

```bash
scripts/deploy-stage10.sh common
```

## Возврат к стенду после выключения

Запустите Docker и выполните `scripts/lab.sh start`. Скрипт поднимет существующий кластер, если он остановлен, обновит локальный kubeconfig и проверит приложение по HTTPS. Данные и образы кластера хранятся на томах Docker, а локальные пароли, CA и результаты проверок — в `.lab/`.

Локальный архив образов этапа 10 создаётся командой `scripts/stage10-image-cache.sh save`. При включении профиля `scripts/deploy-stage10.sh` восстанавливает образы из архива, если их нет в кэше кластера. Также архив можно импортировать вручную с помощью `scripts/stage10-image-cache.sh restore`. Перед импортом скрипт сверяет SHA-256 архива.

## Команды для показа

```bash
scripts/lab.sh observability-on graylog
scripts/lab.sh change-journal elk
scripts/lab.sh change-journal splunk
scripts/lab.sh observability-off
```

`observability-on` включает Grafana, Mailpit и выбранную систему журналирования, затем печатает их адреса. Без имени профиля команда использует активный или последний выбранный через `lab.sh` профиль, а при первом запуске по умолчанию включает Graylog. `change-journal` переключает только журнал. Порты Grafana и Mailpit остаются открыты, если эти сервисы уже включены.

`observability-off` останавливает Grafana, Mailpit и системы журналирования с сохранением их томов. Prometheus, Vector и Alertmanager продолжают работать до остановки кластера командой `scripts/lab.sh stop`. Для проверки доставки уведомлений оставьте Mailpit включённым. Все пробросы привязаны к `127.0.0.1`. После перезагрузки повторите `scripts/lab.sh observability-on`, чтобы открыть их заново.

Vector читает журналы контейнеров узла K3s и добавляет поля `component`, `namespace`, `pod` и время события. В выборку входят все восемь прикладных компонентов — Caddy, HAProxy, Nginx, API, worker, PostgreSQL, Redis и RabbitMQ. Собираются также журналы экспортёров, Prometheus, Grafana и системных подов Kubernetes. Для Caddy сохраняются статус и путь запроса. HTTP-заголовки и параметры URL удаляются. Успешные проверки готовности API отфильтрованы, ошибки готовности сохраняются.

Данные поступают в три дисковые очереди Vector. Каждая вмещает 512 МиБ. При заполнении очереди её новые события отбрасываются, чтобы отключённое направление не остановило остальные. Входы систем журналирования и SMTP доступны по сетевым политикам внутри кластера. Веб-интерфейсы показываются через проброс портов на loopback. Для проверки используется локальная почта с адресами в домене `example.test`.

## Развёртывание систем журналирования

На ноутбуке профили включаются по одному. При переключении предыдущий профиль останавливается, его тома сохраняются. Vector продолжает собирать события и передаёт накопленные журналы после запуска нужного профиля.

Профиль Graylog собирает образ OpenSearch из подписанного архива OpenSearch Min 2.19.6. Поисковый порт доступен только из пода Graylog по сетевой политике.

```bash
scripts/deploy-stage10.sh elk
python3 scripts/check-stage10.py elk

scripts/deploy-stage10.sh graylog
python3 scripts/check-stage10.py graylog

scripts/deploy-stage10.sh splunk
python3 scripts/check-stage10.py splunk
```

| Профиль | Путь журналов | Где искать |
|---|---|---|
| ELK | Vector → Logstash HTTP → Elasticsearch → Kibana | **Discover**, представление «События кампуса» |
| Graylog | Vector → GELF HTTP → Graylog → OpenSearch. MongoDB хранит настройки | **Search**, например `component:api` |
| Splunk | Vector → HTTP Event Collector → индекс `main` | **Search & Reporting**, запрос `index=main sourcetype="campus:json" \| spath \| stats count by component` |

Для выбранного профиля откройте порт в отдельном терминале.

```bash
scripts/lab-kubectl.sh -n events-security port-forward --address 127.0.0.1 service/kibana 5601:5601
scripts/lab-kubectl.sh -n events-security port-forward --address 127.0.0.1 service/graylog 9000:9000
scripts/lab-kubectl.sh -n events-security port-forward --address 127.0.0.1 service/splunk 8000:8000
```

| Веб-интерфейс | Логин | Ключ пароля в `.lab/stage10/credentials.json` |
|---|---|---|
| [Kibana](http://127.0.0.1:5601/) | `elastic` | `ELASTIC_PASSWORD` |
| [Graylog](http://127.0.0.1:9000/) | `admin` | `GRAYLOG_PASSWORD` |
| [Splunk](http://127.0.0.1:8000/) | `admin` | `SPLUNK_PASSWORD` |

Проверка профиля отправляет контрольный запрос и читает результаты поиска из самой системы. Она проверяет все восемь прикладных источников и находит один и тот же запрос в журналах Caddy, HAProxy и API. Результаты сохраняются в `.lab/stage10/`.

Если проверка после переключения профиля ждёт записи PostgreSQL, RabbitMQ, Redis или worker, запустите `scripts/stage10-source-probes.sh`, а затем повторите проверку профиля. Сценарий создаёт свежие диагностические записи через SQL, AMQP, фоновое сохранение Redis и штатную выгрузку CSV. Тестовое мероприятие очищает проверка этапа 9.

## Уведомления

```bash
python3 scripts/check-stage10.py alerts
```

| Событие | Условие | Письмо |
|---|---|---|
| Нештатная ситуация | WAF вернул HTTP 429 при превышении частоты запросов | `FIRING WARNING CampusWafRateLimit` |
| Сбой | Prometheus в течение 20 секунд не видит работающего worker | `FIRING CRITICAL CampusWorkerUnavailable` |
| Восстановление | Worker снова доступен для сбора метрик | `RESOLVED CRITICAL CampusWorkerUnavailable` |

Сценарий временно останавливает worker и возвращает исходное число реплик. Принятые задания CSV на это время остаются в очереди. Сценарий проверяет, что письма действительно появились в Mailpit.

```bash
scripts/lab-kubectl.sh -n events-security port-forward --address 127.0.0.1 service/mailpit 8025:8025
```

Откройте [Mailpit](http://127.0.0.1:8025/) и найдите письма по темам из таблицы.
