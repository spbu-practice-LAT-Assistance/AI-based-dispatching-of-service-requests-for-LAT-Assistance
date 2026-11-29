# Локальный запуск учебного стенда

Руководство для чистой Git-копии. Проверенный профиль использует синтетические данные, Mock NLP, Mock routing, Mock-ранжирование и локальную обработку SLA. У прикладного REST API нет авторизации. Публикуйте его только на loopback.

## Требования и область проверки

- Локальный Docker Engine с Unix-сокетом. На Apple Silicon проверен Docker Desktop с контейнерами Linux ARM64. На Linux команды рассчитаны на локальный ARM64 Engine, но этот вариант хоста отдельно не прогонялся.
- Docker Compose с `!reset`, `!override` и `up --wait`, Buildx и локальный builder `default` с драйвером `docker`. Проверенные версии — Docker Engine 29.5.2 и Docker Compose 5.1.4. `!override` требует Compose 2.24.4 или новее.
- POSIX-оболочка, Git, `tar`, `openssl`, `curl` и `lsof`. Для разбора JSON удобен `jq`. Python и Pixi устанавливаются внутри образа.
- При первой сборке могут потребоваться GHCR, реестр базовых образов и conda-forge. Runtime-профиль не использует реальные бизнес-API. Полная блокировка исходящего трафика не подтверждена. Swagger UI и ReDoc загружают ресурсы с CDN, для показа без них предусмотрен `curl`.

Отдельные этапы сборки, миграции, штатного старта и seed проверены на `5391682`. Сквозное выполнение этого переносимого руководства заново не проводилось. Генерация нового проекта, закрепление PostgreSQL и Redis по digest, обёртки проверок и одноразовые команды с `--rm` адаптированы и проверены статически. Выполняйте блоки по порядку и переходите дальше после успешной проверки.

## 1. Получите исходники и подготовьте рабочий каталог

В существующей чистой копии выполните команды из корня репозитория. Если копии ещё нет, сначала получите её:

```sh
git clone https://github.com/spbu-practice-LAT-Assistance/AI-based-dispatching-of-service-requests-for-LAT-Assistance.git
cd AI-based-dispatching-of-service-requests-for-LAT-Assistance
```

Откройте отдельную оболочку `sh` и оставьте её открытой до конца настройки. Держите трассировку выключенной, чтобы значения реквизитов не попали в журнал. Архив берётся из проверенного коммита, а не из рабочего дерева. Текущую ветку можно оставить без переключения.

```sh
set +x
set -eu
umask 077

lat_rev=5391682634f5040607e9385a79a98ffba1933a8b
git cat-file -e "$lat_rev^{commit}"
lat_run=$(mktemp -d "${TMPDIR:-/tmp}/lat_demo_XXXXXXXX")
lat_run=$(cd "$lat_run" && pwd -P)
lat_project=$(basename "$lat_run" | tr '[:upper:]' '[:lower:]')
lat_app_image="lat-demo-app:$lat_project"
mkdir "$lat_run/source" "$lat_run/docker-cli"
git archive --format=tar -o "$lat_run/source.tar" "$lat_rev"
tar -xf "$lat_run/source.tar" -C "$lat_run/source"
printf 'Учебный каталог: %s\nПроект: %s\n' "$lat_run" "$lat_project"
```

Сохраните выведенный путь к каталогу. В `source` находятся только файлы коммита, включая [Dockerfile](../app/Dockerfile) и [Pixi lock](../app/pixi.lock). Прикладной build context — `source/app`. Локальное окружение, файлы реквизитов и пользовательские данные остаются вне него.

## 2. Выберите локальный Docker и свободные порты

На macOS выберите проверенный сокет Docker Desktop. На Linux задайте путь локального Engine, например `/var/run/docker.sock`. Для rootless Docker подставьте путь своего Unix-сокета. Сверьте путь с доверенной локальной настройкой Engine. Эта инструкция использует абсолютный путь к сокету и очищенное окружение CLI, поэтому активный context, remote endpoint, proxy и Docker credentials рабочего окружения в команды не попадут.

```sh
lat_docker_bin=$(command -v docker)
case "$lat_docker_bin" in /*) ;; *) exit 1 ;; esac
case "$(uname -s)" in
  Darwin) lat_socket="$HOME/.docker/run/docker.sock" ;;
  Linux) lat_socket=/var/run/docker.sock ;;
  *) exit 1 ;;
esac
# Для другого локального Engine задайте здесь подтверждённый путь к Unix-сокету.
case "$lat_socket" in /*) ;; *) exit 1 ;; esac
test -S "$lat_socket"
printf '%s\n' "$lat_docker_bin" > "$lat_run/docker.bin"
printf '%s\n' "$lat_socket" > "$lat_run/docker.socket"
printf '%s\n' "$lat_project" > "$lat_run/project"

cat > "$lat_run/cli.sh" <<'SH'
lat_docker() {
  env -i PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin \
    DOCKER_CONFIG="$lat_run/docker-cli" \
    "$(cat "$lat_run/docker.bin")" \
    --host "unix://$(cat "$lat_run/docker.socket")" "$@"
}
lat_compose() {
  env -i PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin \
    DOCKER_CONFIG="$lat_run/docker-cli" LAT_ENV_FILE="$lat_run/demo.env" \
    "$(cat "$lat_run/docker.bin")" \
    --host "unix://$(cat "$lat_run/docker.socket")" \
    compose -p "$(cat "$lat_run/project")" --project-directory "$lat_run/source" \
    --env-file "$lat_run/demo.env" \
    -f "$lat_run/source/docker-compose.yml" -f "$lat_run/local.compose.yml" "$@"
}
lat_diag() {
  lat_compose -f "$lat_run/diagnostic.compose.yml" run -T --rm --no-deps \
    --pull never --entrypoint /app/.pixi/envs/default/bin/python "$@"
}
lat_psql() {
  lat_compose exec -T postgres psql -X -v ON_ERROR_STOP=1 -U lat_demo -d lat_demo "$@"
}
lat_check_cluster() {
  test "$(lat_compose ps -q postgres)" = "$(cat "$lat_run/postgres.cid")" &&
    test "$(lat_psql -Atc 'SELECT system_identifier FROM pg_control_system()')" \
      = "$(cat "$lat_run/postgres.system-id")"
}
SH
. "$lat_run/cli.sh"

lat_desktop_plugins=/Applications/Docker.app/Contents/Resources/cli-plugins
if test "$(uname -s)" = Darwin && test -d "$lat_desktop_plugins"; then
  mkdir "$lat_run/docker-cli/cli-plugins"
  for lat_plugin in docker-compose docker-buildx; do
    test -x "$lat_desktop_plugins/$lat_plugin"
    ln -s "$lat_desktop_plugins/$lat_plugin" "$lat_run/docker-cli/cli-plugins/$lat_plugin"
  done
fi
lat_docker version --format '{{.Server.Os}}/{{.Server.Arch}}'
test "$(lat_docker version --format '{{.Server.Os}}/{{.Server.Arch}}')" = linux/arm64
lat_docker compose version
lat_docker buildx ls
```

Если после изоляции Docker CLI не видит Compose или Buildx, сначала подключите уже установленные доверенные плагины через `"$lat_run/docker-cli/cli-plugins"`. Пример подключает плагины стандартной установки Docker Desktop. При другом расположении укажите каталог установки, а на Linux используйте установленные плагины Docker. Используйте локальный builder `default` с драйвером `docker`, указывающий на тот же Unix-сокет.

При запущенном другом стенде выберите свободные порты, например другую тройку для нового проекта. Опубликованные порты не совпадают друг с другом.

```sh
lat_app_port=18000
lat_prom_port=19090
lat_grafana_port=13000

test "$lat_app_port" != "$lat_prom_port"
test "$lat_app_port" != "$lat_grafana_port"
test "$lat_prom_port" != "$lat_grafana_port"
command -v lsof >/dev/null
for lat_port in "$lat_app_port" "$lat_prom_port" "$lat_grafana_port"; do
  if lsof -nP -iTCP:"$lat_port" -sTCP:LISTEN; then
    printf 'Порт %s занят.\n' "$lat_port" >&2
    exit 1
  fi
done
```

## 3. Создайте синтетический env и Compose overrides

Базовый [Compose](../docker-compose.yml) публикует PostgreSQL и Redis и монтирует исходники приложения. Поэтому используйте обёртку с override на всех стадиях. `--env-file` передаёт переменные интерполяции Compose, а `LAT_ENV_FILE` указывает тот же приватный файл для `env_file` контейнера приложения. Настройки учтены по [конфигурации приложения](../app/config.py) и [NLP](../app/nlp_config.py). [.env.example](../.env.example) служит справочником. Значения реквизитов следует генерировать заново.

```sh
(
  lat_pg_secret=$(openssl rand -hex 24)
  lat_ui_secret=$(openssl rand -hex 24)
  {
    printf 'POSTGRES_USER=lat_demo\nPOSTGRES_DB=lat_demo\n'
    printf 'POSTGRES_PASSWORD=%s\n' "$lat_pg_secret"
    printf 'DATABASE_URL=postgresql+asyncpg://lat_demo:%s@postgres:5432/lat_demo\n' "$lat_pg_secret"
    printf 'GRAFANA_ADMIN_PASSWORD=%s\n' "$lat_ui_secret"
    printf 'LAT_APP_IMAGE=%s\nLAT_REVISION=%s\n' "$lat_app_image" "$lat_rev"
    printf 'LAT_APP_PORT=%s\nLAT_PROM_PORT=%s\nLAT_GRAFANA_PORT=%s\n' \
      "$lat_app_port" "$lat_prom_port" "$lat_grafana_port"
    cat <<'ENV'
REDIS_URL=redis://redis:6379/0
DEBUG=false
NLP_PROVIDER=mock
ROUTING_PROVIDER=mock
ROUTING_DEMO_ENABLED=true
SELECTION_RANKING_PROVIDER=mock
SELECTION_NOTIFICATION_PROVIDER=module5
ENV
  } > "$lat_run/demo.env"
)
chmod 600 "$lat_run/demo.env"

cat > "$lat_run/local.compose.yml" <<'YAML'
services:
  postgres:
    image: postgres@sha256:f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d
    platform: linux/arm64
    ports: !reset []
  redis:
    image: redis@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe
    platform: linux/arm64
    ports: !reset []
  app:
    image: ${LAT_APP_IMAGE:?Set LAT_APP_IMAGE}
    platform: linux/arm64
    ports: !override ["127.0.0.1:${LAT_APP_PORT:?Set LAT_APP_PORT}:8000"]
    volumes: !reset []
    build:
      labels:
        org.opencontainers.image.revision: "${LAT_REVISION:?Set LAT_REVISION}"
  prometheus:
    platform: linux/arm64
    ports: !override ["127.0.0.1:${LAT_PROM_PORT:?Set LAT_PROM_PORT}:9090"]
  grafana:
    platform: linux/arm64
    ports: !override ["127.0.0.1:${LAT_GRAFANA_PORT:?Set LAT_GRAFANA_PORT}:3000"]
    environment:
      GF_SECURITY_ADMIN_PASSWORD: "${GRAFANA_ADMIN_PASSWORD:?Set GRAFANA_ADMIN_PASSWORD}"
      GF_ANALYTICS_REPORTING_ENABLED: "false"
      GF_ANALYTICS_CHECK_FOR_UPDATES: "false"
      GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES: "false"
      GF_PLUGINS_PREINSTALL_DISABLED: "true"
YAML

cat > "$lat_run/diagnostic.compose.yml" <<'YAML'
services:
  app:
    healthcheck:
      disable: true
    read_only: true
YAML

lat_compose config --quiet
lat_compose -f "$lat_run/diagnostic.compose.yml" config --quiet
lat_compose config --services
lat_compose config --images
```

Итоговый состав — `postgres`, `redis`, `app`, `prometheus`, `grafana`. У PostgreSQL и Redis нет host-портов, у app нет runtime-монта исходников. Compose создаёт собственную сеть `lat_network` и тома `pgdata` и `grafana_data` с префиксом имени проекта. Override для диагностики применяется только к одноразовым контейнерам. Вывод полного `compose config` содержит значения env. Для проверки пользуйтесь `--quiet` и перечислениями сервисов и образов.

## 4. Сверьте образы и соберите приложение

PostgreSQL и Redis в override закреплены по digest Linux ARM64, наблюдавшимся в проверенной установке. Prometheus и Grafana уже закреплены в базовом Compose. Базовый образ Pixi указан в [Dockerfile](../app/Dockerfile). Тег приложения уникален для проекта. Если он уже занят или обнаружены ресурсы с тем же именем проекта, создайте другой учебный каталог и проект.

```sh
lat_owned=$(lat_docker container ls -aq --filter "label=com.docker.compose.project=$lat_project")
test -z "$lat_owned"
lat_existing_volumes=$(lat_docker volume ls -q)
lat_existing_networks=$(lat_docker network ls --format '{{.Name}}')
if printf '%s\n' "$lat_existing_volumes" | grep -Fxq -e "${lat_project}_pgdata" -e "${lat_project}_grafana_data"; then
  exit 1
fi
if printf '%s\n' "$lat_existing_networks" | grep -Fxq "${lat_project}_lat_network"; then
  exit 1
fi

lat_existing_images=$(lat_docker image ls --format '{{.Repository}}:{{.Tag}}')
if printf '%s\n' "$lat_existing_images" | grep -Fxq "$lat_app_image"; then
  printf 'Тег %s уже существует.\n' "$lat_app_image" >&2
  exit 1
fi

lat_pixi_image=$(awk '$1 == "FROM" {print $2; exit}' "$lat_run/source/app/Dockerfile")
lat_service_images=$(lat_compose config --images)
for lat_image in "$lat_pixi_image" $lat_service_images; do
  test "$lat_image" != "$lat_app_image" || continue
  case "$lat_image" in *@sha256:*) ;; *) exit 1 ;; esac
  if ! lat_docker image inspect "$lat_image" >/dev/null 2>&1; then
    lat_docker image pull --platform linux/arm64 "$lat_image"
  fi
  test "$(lat_docker image inspect --format '{{.Os}}/{{.Architecture}}' "$lat_image")" = linux/arm64
done

lat_compose --progress plain build --builder default --no-cache app
lat_docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' "$lat_app_image"
test "$(lat_docker image inspect --format '{{.Os}}/{{.Architecture}}' "$lat_app_image")" = linux/arm64
lat_docker image inspect --format '{{.Id}}' "$lat_app_image" > "$lat_run/app.image-id"
```

Dockerfile выполняет `pixi install --locked`, фиксируя зависимости по lock. На проверенной сборке установлены Python 3.12.16 и Pixi 0.85.0, сверены все 110 записей ARM64 из lock. При недоступном digest, несовпадении платформы или недоступном builder остановитесь на диагностике. Загрузка по плавающим тегам может изменить образы других проектов.

## 5. Запустите PostgreSQL и проверьте идентичность

Первый запуск выполняется только в новом проекте без существующего тома. Перед миграциями проверьте контейнер, том, БД, роль и системный идентификатор PostgreSQL. В новой БД схема `public` пуста.

```sh
lat_compose up -d --wait --no-build --pull never postgres
lat_pg_cid=$(lat_compose ps -q postgres)
test -n "$lat_pg_cid"
test "$(lat_docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$lat_pg_cid")" = "$lat_project"
test "$(lat_docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}' "$lat_pg_cid")" = "${lat_project}_pgdata"
test "$(lat_docker inspect --format '{{.Image}}' "$lat_pg_cid")" = \
  "$(lat_docker image inspect --format '{{.Id}}' "$(lat_compose config --images postgres)")"
test "$(lat_psql -Atc 'SELECT current_database(), current_user')" = 'lat_demo|lat_demo'
lat_psql -Atc 'SHOW server_version'
lat_system_id=$(lat_psql -Atc 'SELECT system_identifier FROM pg_control_system()')
case "$lat_system_id" in ''|*[!0-9]*) exit 1 ;; esac
test "$(lat_psql -Atc "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace")" = 0
test "$(lat_psql -Atc "SELECT count(*) FROM pg_type WHERE typnamespace = 'public'::regnamespace")" = 0
```

Подтвердите тот же кластер из образа приложения через его `DATABASE_URL`. Диагностический контейнер подключается к сети проекта, проверяет адрес назначения и выполняет только SQL-чтение. Для продолжения обе проверки должны совпасть.

```sh
lat_diag -e LAT_EXPECTED_PG_ID="$lat_system_id" app -B -c '
import asyncio
import os
from sqlalchemy import make_url, text
from config import settings
from database import engine

async def main():
    target = make_url(settings.DATABASE_URL)
    assert (target.host, target.port, target.database, target.username) == ("postgres", 5432, "lat_demo", "lat_demo")
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SET TRANSACTION READ ONLY"))
            result = await conn.execute(text("SELECT current_database(), current_user, system_identifier::text FROM pg_control_system()"))
            assert tuple(result.one()) == ("lat_demo", "lat_demo", os.environ["LAT_EXPECTED_PG_ID"])
    finally:
        await engine.dispose()

asyncio.run(main())
'
printf '%s\n' "$lat_pg_cid" > "$lat_run/postgres.cid"
printf '%s\n' "$lat_system_id" > "$lat_run/postgres.system-id"
```

## 6. Примените миграции

Запускайте Alembic через установленный Python из app image, до запуска штатного CMD. Миграция относится только к только что подтверждённой учебной БД.

```sh
lat_check_cluster
test "$(lat_docker image inspect --format '{{.Id}}' "$lat_app_image")" = "$(cat "$lat_run/app.image-id")"
lat_diag app -B -m alembic upgrade head
lat_diag app -B -m alembic current --check-heads
test "$(lat_psql -Atc 'SELECT version_num FROM alembic_version')" = 0005_module5_sla
```

### Расхождения ORM и схемы

На проверенной версии успешно применены пять миграций, итоговая ревизия — `0005_module5_sla`. В PostgreSQL 16.16 подтверждены десять предметных таблиц и служебная таблица `alembic_version`.

Последний `alembic check` завершился кодом `255` из-за четырёх расхождений.

| Объект | Различие |
| --- | --- |
| `contractor_ratings.note` | В БД есть server default, ORM задаёт default на стороне Python. |
| `assignment_attempts.late_response_at` | В БД отсутствует комментарий, заданный в ORM. |
| `recommendations.candidates` | В БД отсутствует комментарий, заданный в ORM. |
| `sla_cases.details` | В БД отсутствует комментарий, заданный в ORM. |

Для локального стенда baseline эти расхождения были приняты при подтверждённой ревизии и неизменной структуре. `current --check-heads` сравнивает применённую ревизию с head. `alembic check` сравнивает схему и ORM. Успех первой команды не заменяет результат второй. При иных расхождениях или ошибке штатного старта проверьте причину. Не исправляйте схему ручным DDL и не применяйте `stamp` для обхода проверки.

## 7. Запустите приложение и мониторинг

```sh
lat_check_cluster
lat_compose up -d --no-deps --wait --wait-timeout 35 --no-build --pull never redis
lat_compose exec -T redis redis-cli ping
lat_compose up -d --no-deps --wait --wait-timeout 35 --no-build --pull never app
lat_compose up -d --no-deps --wait --wait-timeout 35 --no-build --pull never prometheus
lat_compose up -d --no-deps --wait --wait-timeout 35 --no-build --pull never grafana
lat_compose ps

lat_base="http://$(lat_compose port app 8000)"
lat_prom="http://$(lat_compose port prometheus 9090)"
lat_grafana="http://$(lat_compose port grafana 3000)"
curl -q --noproxy '*' -fsS "$lat_base/health"
curl -q --noproxy '*' -fsS "$lat_base/openapi.json" > "$lat_run/openapi.json"
curl -q --noproxy '*' -fsS "$lat_prom/-/ready"
curl -q --noproxy '*' -fsS "$lat_grafana/api/health"
```

Ожидаются `PONG` и `{"status":"ok","database":true,"redis":true}`, порядок ключей может отличаться. App выполняет штатный CMD из Dockerfile с проверкой head и запуском Uvicorn. Во вкладке **Targets** Prometheus проверьте `lat-app`. После первого scrape target должен стать `up`. Grafana использует [provisioned datasource Prometheus](../monitoring/grafana/provisioning/datasources/prometheus.yml). Локальная учётная запись Grafana — `admin` с отдельно сгенерированным значением из приватного env.

## 8. Однократно загрузите синтетических исполнителей

На новом учебном стенде сразу после миграций и до демонстрации должны отсутствовать заявки, исполнители и рейтинги. Скрипт обновляет строки с уже известными ID, поэтому для сохранённого стенда seed пропустите. При сбое проверьте БД прежде, чем принимать решение о повторном запуске.

```sh
lat_check_cluster
test ! -e "$lat_run/seed.done"
test "$(lat_psql -Atc 'SELECT (SELECT count(*) FROM service_requests), (SELECT count(*) FROM contractors), (SELECT count(*) FROM contractor_ratings)')" = '0|0|0'

lat_diag -v "$lat_run/source/mock_data/sample_contractors.json:/mock_data/sample_contractors.json:ro" \
  app -B seed_contractors.py

test "$(lat_psql -Atc 'SELECT (SELECT count(*) FROM contractors), (SELECT count(*) FROM contractor_ratings)')" = '8|8'
: > "$lat_run/seed.done"
```

Загружается только [синтетический набор](../mock_data/sample_contractors.json). После seed переходите к [демонстрационному сценарию](demo-guide.md).

## 9. Остановка и повторный запуск с сохранением данных

```sh
lat_compose ps
lat_compose stop app grafana prometheus redis postgres
```

`stop` сохраняет контейнеры, сеть, `pgdata`, `grafana_data` и image tags. Сохраните указанный на первом шаге приватный каталог с архивом и настройками. В новой оболочке задайте `lat_run` сохранённым путём, затем восстановите функции. Повторный запуск использует те же контейнеры и реквизиты.

```sh
set -eu
. "$lat_run/cli.sh"
lat_compose start --wait postgres redis
lat_check_cluster
test "$(lat_psql -Atc 'SELECT version_num FROM alembic_version')" = 0005_module5_sla
lat_compose start --wait app prometheus grafana
lat_base="http://$(lat_compose port app 8000)"
curl -q --noproxy '*' -fsS "$lat_base/health"
```

При необходимости чистых данных создайте новый проект по шагам 1–8 с другой БД, портами и однократным seed. Сохранённый проект и его данные останутся доступными для проверки. Системные сети Docker и ресурсы других проектов в этой процедуре не меняются.
