#!/usr/bin/env bash
# Главная команда итогового стенда. setup подготавливает Kubernetes и все
# этапы по порядку. deploy обновляет образы приложения в существующем кластере.
# start и stop управляют кластером. Остальные команды помогают показать
# интерфейсы мониторинга, выбрать журналы и получить локальные пароли.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077

k=scripts/lab-kubectl.sh
cluster=university-events
node="k3d-$cluster-server-0"
url=https://127.0.0.1:8092

usage() {
  cat <<'EOF'
scripts/lab.sh setup [graylog|elk|splunk|common]  Установить итоговый стенд (по умолчанию Graylog)
scripts/lab.sh start                             Запустить существующий стенд
scripts/lab.sh stop                              Остановить кластер с сохранением данных
scripts/lab.sh deploy                            Собрать и выложить код в существующий стенд
scripts/lab.sh observability-on [graylog|elk|splunk]  Включить Grafana, Mailpit и одну систему журналирования
scripts/lab.sh change-journal graylog|elk|splunk      Переключить систему журналирования
scripts/lab.sh observability-off                     Остановить Grafana, Mailpit и системы журналирования
scripts/lab.sh show-links                            Показать адреса доступных интерфейсов
scripts/lab.sh get-password main-admin|main-user|grafana|graylog|elk|splunk
                                                      Показать пароль в терминале
EOF
}

command=${1:-help}
profile=${2-graylog}
# Справка, show-links и get-password не требуют запущенного Docker.
# Они читают локальные файлы или проверяют уже открытые интерфейсы.
case "$command" in
  help|-h|--help) usage; exit 0 ;;
  show-links)
    (( $# == 1 )) || { usage >&2; exit 2; }
    exec python3 scripts/lab_observability.py show-links "$url"
    ;;
  get-password)
    (( $# == 2 )) || { usage >&2; exit 2; }
    case "$2" in main-admin|main-user|grafana|graylog|elk|splunk) ;; *) usage >&2; exit 2 ;; esac
    exec python3 scripts/lab_passwords.py "$2"
    ;;
  setup)
    case "$profile" in graylog|elk|splunk|common) ;; *) usage >&2; exit 2 ;; esac
    (( $# <= 2 )) || { usage >&2; exit 2; }
    ;;
  observability-on|change-journal)
    profile=${2:-}
    case "$command:$profile" in
      observability-on:|observability-on:graylog|observability-on:elk|observability-on:splunk|change-journal:graylog|change-journal:elk|change-journal:splunk) ;;
      *) usage >&2; exit 2 ;;
    esac
    (( $# <= 2 )) || { usage >&2; exit 2; }
    ;;
  start|stop|deploy|observability-off) (( $# == 1 )) || { usage >&2; exit 2; } ;;
  *) usage >&2; exit 2 ;;
esac

if ! docker info --format '{{.ServerVersion}}' >/dev/null; then
  printf 'Запустите Docker и проверьте доступ текущего пользователя к нему.\n' >&2
  exit 1
fi
mkdir -p .lab
# flock не даёт двум командам одновременно менять состояние стенда.
# Это важно, когда в другом терминале ещё выполняется деплой или
# переключение системы журналирования.
exec 9>.lab/lab.lock
flock 9
if [[ "$command" != setup ]] && ! docker inspect --type=container "$node" >/dev/null 2>&1; then
  printf 'Кластер %s отсутствует. Для первой установки выполните scripts/lab.sh setup.\n' "$cluster" >&2
  exit 1
fi

# Сначала закрываем пробросы интерфейсов на ноутбуке. k3d stop
# останавливает сам кластер, сохраняя ресурсы и диски для start.
if [[ "$command" == stop ]]; then
  python3 scripts/lab_observability.py close
  running=$(docker inspect --format '{{.State.Running}}' "$node")
  if [[ "$running" == true ]]; then
    if [[ ! -x .lab/bin/k3d ]]; then
      printf 'Не найден .lab/bin/k3d. Восстановите его командой scripts/lab.sh start, затем повторите stop.\n' >&2
      exit 1
    fi
    .lab/bin/k3d cluster stop "$cluster"
  fi
  printf 'Кластер %s остановлен. Для запуска выполните scripts/lab.sh start.\n' "$cluster"
  exit 0
fi

# Показ мониторинга работает только при запущенном существующем
# кластере. Для выключенного стенда выключение витрин ограничено
# закрытием возможных оставшихся локальных пробросов.
case "$command" in
  observability-on|observability-off|change-journal)
    if [[ "$(docker inspect --format '{{.State.Running}}' "$node")" != true ]]; then
      if [[ "$command" == observability-off ]]; then
        python3 scripts/lab_observability.py close
        printf 'Кластер уже остановлен.\n'
        exit 0
      fi
      printf 'Запустите кластер командой scripts/lab.sh start.\n' >&2
      exit 1
    fi
    exec python3 scripts/lab_observability.py "$command" "$profile"
    ;;
esac

scripts/lab-bootstrap.sh

web_target() {
  "$k" -n events-edge get service/web --ignore-not-found -o 'jsonpath={.spec.selector.app}'
}

wait_app() {
  "$k" -n events-app rollout status deployment/api --timeout=240s
  "$k" -n events-app rollout status deployment/worker --timeout=240s
  "$k" -n events-edge rollout status deployment/frontend --timeout=180s
}

# Строим образ из выбранной папки. Тег release содержит ID образа,
# поэтому смена содержимого меняет ссылку в Deployment и запускает
# обновление реплик.
build_image() {
  local name=$1 context=$2 id image
  local build_tag="university-events-$name:build"
  docker build -t "$build_tag" "$context" >&2 || return
  id=$(docker image inspect --format '{{.Id}}' "$build_tag") || return
  image="university-events-$name:release-${id#sha256:}"
  docker tag "$id" "$image" || return
  printf '%s\n' "$image"
}

target=$(web_target)
# setup проходит накопленные этапы по порядку. Если HTTPS-шлюз
# уже есть, базовая установка этапов 4–7 пропускается. На обычном
# deploy меняются образы API, worker и frontend.
case "$command" in
  setup)
    if [[ "$target" != gateway ]]; then
      scripts/deploy-stage4.sh
      scripts/deploy-stage5.sh
      scripts/deploy-stage6.sh
      scripts/deploy-stage7.sh
    fi
    scripts/deploy-stage9.sh
    scripts/deploy-stage10.sh "$profile"
    ;;
  start|deploy)
    if [[ "$target" != gateway ]]; then
      printf 'На кластере ещё не настроен HTTPS-шлюз. Выполните scripts/lab.sh setup.\n' >&2
      exit 1
    fi
    if [[ "$command" == deploy ]]; then
      app_image=$(build_image app .)
      frontend_image=$(build_image frontend frontend)
      # Оба образа должны быть доступны узлу до обновления Deployment.
      # Сначала поднимаем новую версию API, затем обновляем worker и сайт.
      scripts/lab-import.sh "$app_image" "$frontend_image"

      "$k" -n events-app set image deployment/api "api=$app_image"
      "$k" -n events-app rollout status deployment/api --timeout=240s
      "$k" -n events-app set image deployment/worker "worker=$app_image"
      "$k" -n events-edge set image deployment/frontend "nginx=$frontend_image"
    fi
    ;;
esac

# После готовности подов проверяем настоящий URL через HTTPS с доверенной CA.
# Повторные попытки позволяют переждать короткий период между готовностью
# Deployment и доступностью маршрута через шлюз.
wait_app
"$k" -n events-edge rollout status deployment/gateway --timeout=180s
curl --fail --silent --show-error --retry-all-errors --retry 12 --retry-delay 5 --max-time 5 \
  --cacert .lab/pki/ca.crt "$url/api/hello"
printf '\n'
# Администратор уже готов после этапа 7. Теперь создаём обычного
# студента user через готовый API и сохраняем локальный пароль.
if [[ "$command" == setup ]]; then
  python3 scripts/lab_passwords.py provision-user "$url"
fi
printf 'Приложение доступно на %s/\n' "$url"
