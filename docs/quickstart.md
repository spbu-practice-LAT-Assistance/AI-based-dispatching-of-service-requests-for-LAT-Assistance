# Локальный запуск учебного стенда

Это инструкция для локального учебного показа на синтетических данных. Профиль использует Mock NLP, Mock routing, ранжирование МС3 (`rating-v2`) и локальный обработчик МС5. У прикладного REST API нет авторизации. Используйте Compose override из этой инструкции, держите app, Prometheus и Grafana на loopback и оставляйте PostgreSQL и Redis внутри сети проекта. Исторические команды Compose из документации МС1 для этого показа не подходят.

## Требования и область проверки

- Локальный Docker Engine с Unix-сокетом. На Apple Silicon проверен Docker Desktop с контейнерами Linux ARM64. На Linux команды рассчитаны на локальный ARM64 Engine, но этот вариант хоста отдельно не прогонялся.
- Docker Compose с `!reset`, `!override` и `up --wait`, Buildx и локальный builder `default` с драйвером `docker`. Проверенные версии — Docker Engine 29.5.2 и Docker Compose 5.1.4. `!override` требует Compose 2.24.4 или новее.
- POSIX-оболочка, Git, `tar`, `openssl`, `curl`, `lsof` и `jq` для интеграционного сценария. Python и Pixi устанавливаются внутри образа.
- Для сборки без локального кэша нужен доступ к реестрам образов и conda-forge. Учебные провайдеры работают с синтетическими данными. Для показа без доступа к CDN Swagger используйте `/openapi.json` и `curl`.

<a id="profile-verification"></a>

Контрольный прогон 5 декабря 2026 года подтвердил учебный профиль на синтетических данных. PostgreSQL 16.16 — 340 из 340 тестов. Offline — 244 успешных теста и 96 ожидаемых пропусков из 340. Ошибок и падений тестов не было. Прошли 12 из 12 smoke-проверок, пять из пяти демонстрационных сценариев и проверка 15 прикладных операций OpenAPI. После `SIGKILL` тестового процесса восстановилась исходная операция с прежними дедлайнами и единственным назначением. После штатного перезапуска данные сохранились без повторной загрузки.

Проверяли снимок интеграционного рабочего дерева на Linux ARM64 с локальным Pixi-окружением, все 110 установленных записей которого сверили с lock-файлом. Подтверждены loopback-привязки app, Prometheus и Grafana и отсутствие портов хоста у PostgreSQL и Redis. Исходящий маршрут в проверочном контуре отключили отдельно. Сборку с пустым кэшем, загрузку Swagger CDN в браузере и буквальное выполнение всех команд на новом компьютере отдельно не проверяли.

В декабре STAB-08B проверил HTTP lifecycle, перезапуск и восстановление `/health` при отказе Redis. STAB-08B-M подтвердил scrape Prometheus и запрос из Grafana. Эти результаты получены в отдельном инструментированном Compose-контуре без host-портов. Перед показом проверьте запуск и мониторинг в своём свежем учебном контуре.

## 1. Получите исходники и подготовьте рабочий каталог

В существующей чистой копии выполните команды из корня репозитория. Если копии ещё нет, сначала получите её:

```sh
git clone https://github.com/spbu-practice-LAT-Assistance/AI-based-dispatching-of-service-requests-for-LAT-Assistance.git
cd AI-based-dispatching-of-service-requests-for-LAT-Assistance
```

Откройте отдельную оболочку `sh` и оставьте её открытой до конца настройки. Держите трассировку выключенной, чтобы реквизиты не попали в журнал. Задайте `RELEASE_REF` ревизией согласованного выпуска, доступной в локальной копии. Используйте `RELEASE_REF=HEAD` только если уже сверили, что на HEAD находится нужный коммит. Текущую ветку можно оставить без переключения.

`git archive` включает только файлы выбранного коммита. Если для проверки нужны незакоммиченные правки, подготавливайте отдельный снимок рабочего дерева и сверяйте контрольные суммы файлов. Команды ниже архивируют Git-объект, указанный в `RELEASE_REF`. Для проверки portable candidate задайте его точный parent в `RELEASE_REF`, абсолютный путь к patch в `LAT_PORTABLE_PATCH` и SHA-256 из манифеста в `LAT_PORTABLE_SHA256`. Полученный исходник сверьте по всем путям, хешам и режимам с манифестом кандидата перед сборкой.

```sh
set +x
set -eu
umask 077

: "${RELEASE_REF:?Укажите локальную Git-ревизию или точный parent portable candidate}"
lat_rev=$(git rev-parse --verify --end-of-options "${RELEASE_REF}^{commit}")
printf 'Полный SHA выпуска: %s\n' "$lat_rev"
lat_run=$(mktemp -d "${TMPDIR:-/tmp}/lat_demo_XXXXXXXX")
lat_run=$(cd "$lat_run" && pwd -P)
lat_project=$(basename "$lat_run" | tr '[:upper:]' '[:lower:]')
lat_app_image="lat-demo-app:$lat_project"
mkdir "$lat_run/source" "$lat_run/docker-cli"
git archive --format=tar -o "$lat_run/source.tar" "$lat_rev"
openssl dgst -sha256 "$lat_run/source.tar" > "$lat_run/source.sha256"
tar -xf "$lat_run/source.tar" -C "$lat_run/source"
if test -n "${LAT_PORTABLE_PATCH:-}"; then
  : "${LAT_PORTABLE_SHA256:?Укажите SHA-256 из манифеста кандидата}"
  case "$LAT_PORTABLE_PATCH" in /*) ;; *) exit 1 ;; esac
  test "$(openssl dgst -sha256 -r "$LAT_PORTABLE_PATCH" | awk '{print $1}')" = "$LAT_PORTABLE_SHA256"
  (cd "$lat_run/source" && git apply --check "$LAT_PORTABLE_PATCH" && git apply "$LAT_PORTABLE_PATCH")
  printf '%s\n' "$LAT_PORTABLE_SHA256" > "$lat_run/portable-patch.sha256"
fi
test -f "$lat_run/source/app/migrations/versions/0007_dispatch_operations.py"
test -f "$lat_run/source/app/migrations/versions/0010_assignment_reservation.py"
test -f "$lat_run/source/app/migrations/versions/0011_dispatch_failure_code.py"
test -f "$lat_run/source/docs/examples/demo-requests.json"
printf 'Учебный каталог: %s\nПроект: %s\n' "$lat_run" "$lat_project"
```

Сохраните выведенный путь к каталогу. В `source` находятся файлы указанной ревизии и, при проверке portable candidate, подтверждённые изменения patch, включая [Dockerfile](../app/Dockerfile) и [Pixi lock](../app/pixi.lock). Прикладной build context — `source/app`. Для portable candidate метка `org.opencontainers.image.revision` указывает parent. Сохраните SHA-256 patch, проверенный инвентарь файлов и ID собранного образа вместе. Локальное окружение, файлы реквизитов и пользовательские данные остаются вне него.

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
SELECTION_RANKING_PROVIDER=module3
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

Итоговый состав — `postgres`, `redis`, `app`, `prometheus`, `grafana`. Override убирает host-порты PostgreSQL и Redis и монтирование исходников в app. App, Prometheus и Grafana привязаны к `127.0.0.1`. Compose создаёт собственную сеть `lat_network` и тома `pgdata` и `grafana_data` с префиксом имени проекта. Override для диагностики применяется только к одноразовым контейнерам. Вывод полного `compose config` содержит значения env. Для проверки пользуйтесь `--quiet` и перечислениями сервисов и образов.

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
test "$(lat_docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$lat_app_image")" = "$lat_rev"
lat_docker image inspect --format '{{.Id}}' "$lat_app_image" > "$lat_run/app.image-id"
```

Dockerfile устанавливает зависимости из lock-файла через `pixi install --locked`. В контрольном прогоне использовали Python 3.12.16 и Pixi 0.85.0. При недоступном digest, несовпадении платформы или недоступном builder выясните причину до запуска.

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
test "$(lat_psql -Atc 'SELECT version_num FROM alembic_version')" = 0011_dispatch_failure_code
```

### Цепочка миграций

Линейная цепочка — `0001_service_requests` → `0002_module1_models` → `0003_contractor_rating` → `0004_module2_models` → `0005_module5_sla` → `0006_schema_metadata` → `0007_dispatch_operations` → `8de3351c2875` → `0008_execution_overdue_reason` → `0009_assignment_completed_status` → `0010_assignment_reservation` → `0011_dispatch_failure_code`. Проверьте текущий head до запуска приложения.

В ORM согласован серверный default для `contractor_ratings.note`, а миграция метаданных добавляет недостающие комментарии к `assignment_attempts.late_response_at`, `recommendations.candidates` и `sla_cases.details`. На историческом контрольном прогоне схемы 0007 `current --check-heads` подтвердил `0007_dispatch_operations`, а `alembic check` завершился с кодом 0 до и после регрессии. Переход с `0005_module5_sla` на отдельной БД сохранил синтетическую строку. При расхождении схемы и ORM выясните причину до запуска приложения.

## 7. Однократно загрузите синтетических исполнителей

Выполните этот шаг после миграций на новом учебном PostgreSQL. Seed проверяет все таблицы приложения под транзакционной блокировкой. При наличии данных он завершится с кодом 1 до записи. Для сохранённого стенда переходите к запуску с существующей базой.

```sh
lat_check_cluster
lat_diag -v "$lat_run/source/mock_data/sample_contractors.json:/mock_data/sample_contractors.json:ro" \
  app -B seed_contractors.py

test "$(lat_psql -Atc 'SELECT (SELECT count(*) FROM contractors), (SELECT count(*) FROM contractor_ratings), (SELECT count(*) FROM contractor_service_prices), (SELECT count(*) FROM contractors WHERE empty_profile IS NOT NULL AND loaded_profile IS NOT NULL)')" = '30|30|73|30'
```

Команда загружает [синтетический набор](../mock_data/sample_contractors.json) одной транзакцией.

## 8. Запустите приложение и мониторинг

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

Ожидаются `PONG` и HTTP 200 с `{"status":"ok","database":true,"redis":true,"version":"0.1.0"}`. Если недоступна одна из зависимостей, `/health` возвращает HTTP 503 и `status: "degraded"`. Штатный CMD запускает Uvicorn. Проверка head выполняется отдельно на шаге 6 перед запуском. Во вкладке **Targets** Prometheus проверьте `lat-app`. После первого scrape target должен стать `up`. Grafana использует [настроенный источник Prometheus](../monitoring/grafana/provisioning/datasources/prometheus.yml). Отдельно проверьте datasource Grafana запросом `up{job="lat-app"}` и убедитесь, что значение равно 1. Локальная учётная запись Grafana — `admin` с отдельно сгенерированным значением из приватного env.

<a id="integration-demo"></a>

## Интеграционный сценарий

Пять проверенных сценариев описаны на основе [синтетических примеров](examples/demo-requests.json) и текущих маршрутов. Используйте `curl` из блоков ниже или выполните те же операции в Swagger по адресу `$lat_base/docs`.

### Создание, разбор и назначение

Выполните основной путь одним блоком. После начала подбора примите текущий оффер до его `expires_at`.

```sh
lat_base="http://$(lat_compose port app 8000)"
lat_cases="$lat_run/source/docs/examples/demo-requests.json"
lat_http() { curl -q --noproxy '*' -fsS "$@"; }
lat_http "$lat_base/health" |
  jq -e '.status == "ok" and .database and .redis and (.version | type == "string")'

jq '.main | del(.external_id)' "$lat_cases" > "$lat_run/request.json"
lat_http -H 'Content-Type: application/json' --data-binary @"$lat_run/request.json" \
  "$lat_base/api/v1/requests" > "$lat_run/card.json"
lat_request_id=$(jq -er '.id' "$lat_run/card.json")
lat_request="$lat_base/api/v1/requests/$lat_request_id"
lat_http -X POST "$lat_request/parse" > "$lat_run/parsed.json"
jq -e '.status == "parsed" and .revision == .validated_revision
  and .missing_fields == [] and .blocking_reasons == []' "$lat_run/parsed.json"
lat_revision=$(jq -er '.revision' "$lat_run/parsed.json")

lat_http -X POST "$lat_request/assign" > "$lat_run/assign-created.json"
lat_http "$lat_request/assignment" > "$lat_run/assignment.json"
jq -e --argjson revision "$lat_revision" \
  '.request_revision == $revision and .status == "searching"' "$lat_run/assignment.json"
lat_assignment_id=$(jq -er '.id' "$lat_run/assignment.json")
lat_attempt_id=$(jq -er '.attempts[] | select(.status == "offered") | .id' "$lat_run/assignment.json")
lat_assignment="$lat_base/api/v1/assignments/$lat_assignment_id"
lat_http -X POST "$lat_assignment/attempts/$lat_attempt_id/accept" > "$lat_run/accepted.json"
jq -e '.status == "assigned" and .assigned_contractor_id != null' "$lat_run/accepted.json"

lat_code=$(curl -q --noproxy '*' -sS -X POST -o "$lat_run/repeated-assign.json" \
  -w '%{http_code}' "$lat_request/assign")
test "$lat_code" = 409
jq -e '.detail == "dispatch_already_started"' "$lat_run/repeated-assign.json"
lat_http "$lat_request/assignment" | jq -e '{id, status, assigned_contractor_id}'
```

Создание возвращает HTTP 201. Успешные разбор, подбор, чтение и принятие оффера возвращают HTTP 200. Ревизия подбора берётся из карточки сервером. Для публичного подбора нужны профиль `towing` и корректные пары координат для подачи и назначения. Ранжирование МС3 вычисляет технический `estimated_price` по тарифу и времени обоих плеч. При отсутствующей или непредставимой оценке поле попытки равно `null`. При принятии предложения известная оценка сохраняется как `assigned_price`. Для чтения результата можно также использовать `GET /api/v1/assignments/{assignment_id}`.

### Закрытие SLA и отдельный расчёт МС4

При подтверждении назначения с ETA локальный МС5 открывает контроль исполнения. `/complete` закрывает этот контроль и возвращает время закрытия, соблюдение срока, исполнителя и пересчитанный рейтинг. Карточка и назначение переходят в `completed`, подтверждённый резерв высвобождается один раз. Повторный вызов и непригодный контекст завершения возвращают 409. Отдельного REST API для чтения SLA и рейтинга в учебном профиле нет.

```sh
lat_http -X POST "$lat_request/complete" > "$lat_run/completed.json"
jq -e 'select(.assignment_status == "completed" and .assignment_transitioned) | {completed_at, deadline_met, contractor_id, rating_score, rating_is_neutral}' "$lat_run/completed.json"
jq '.route' "$lat_cases" > "$lat_run/route.json"
lat_http -H 'Content-Type: application/json' --data-binary @"$lat_run/route.json" \
  "$lat_base/api/v1/routing/plan" | jq -e 'select(.status == "ok") | {approach, tow}'
```

Ожидаются два плеча маршрута, подача и перевозка. Подбор использует тот же провайдер МС4 внутри МС3. При `ROUTING_DEMO_ENABLED=false` публичный `POST /api/v1/routing/plan` возвращает 404. Внутренний расчёт подбора доступен независимо от этого флага.

### Уточнение и эскалация

- **Неполная заявка.** Создайте отдельную карточку из `negative`, выполните `/parse` и проверьте `needs_clarification`. `/assign` должен вернуть `409 request_not_ready`. Прочтите карточку через `GET /api/v1/requests/{id}`. В `negative_patch` подставьте текущую `revision` в `expected_revision`, передайте JSON в `PATCH /api/v1/requests/{id}` и повторите разбор. К назначению переходите после `parsed` и проверки совпадения ревизий.
- **Каскад отказов.** Создайте отдельную карточку из `cascade`, разберите и запустите подбор. Для текущей попытки вызовите `POST /api/v1/assignments/{assignment_id}/attempts/{attempt_id}/reject` с JSON из `reject_first`. Если выдан следующий оффер, возьмите его ID из актуального результата и используйте `reject_second` для следующего отказа. При наличии дальнейших офферов продолжайте по текущим ID до исчерпания кандидатов или окна. Через GET проверьте `status: "escalated"`, `escalation_reason` и попытки. Истечение офферов или окна обрабатывает фоновый watcher. `POST /api/v1/assignments/process-timeouts` запускает эту проверку штатным запросом.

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
test "$(lat_psql -Atc 'SELECT version_num FROM alembic_version')" = 0011_dispatch_failure_code
lat_compose start --wait app prometheus grafana
lat_base="http://$(lat_compose port app 8000)"
curl -q --noproxy '*' -fsS "$lat_base/health"
```

При переходе на новый образ проверьте тот же volume и физический cluster ID. После проверки совместимости и актуального head пересоздайте app из нового образа. Шаг 7 выполняется только для новой пустой синтетической БД.

При необходимости чистых данных создайте новый проект по шагам 1–8 с другой БД, портами и однократным seed. Сохранённый проект и его данные останутся доступными для проверки. Системные сети Docker и ресурсы других проектов в этой процедуре не меняются.

<a id="dispatch-recovery"></a>

## Сопровождение диспетчеризации

`dispatch_operations` сохраняет первичную операцию по заявке и её ревизии в той же транзакции, что переход карточки в `dispatching` и событие истории. Если процесс остановился, recovery worker после запуска подхватывает операции с истёкшим lease или наступившим временем повтора. Воркер включён по умолчанию.

| Состояние операции | Значение |
| --- | --- |
| `running` | Обработка с действующим или ожидающим восстановления lease. |
| `pending` | Ожидание повторного захвата по `next_attempt_at`. |
| `completed` | Сохранён результат первичной диспетчеризации. Завершение услуги относится к отдельному жизненному циклу. |
| `failed` | Карточка может перейти в `escalated` без назначения и локального SLA-события. |
| `manual_review` | Неоднозначный результат, в том числе у старых заявок без записи операции, требует ручной сверки. Карточка может остаться `dispatching`. |

Технические значения по умолчанию для учебного профиля — бюджет подготовки 45 секунд, в том числе 5 секунд на финализацию, lease 12 секунд, до трёх захватов с первым, окно каскада 240 секунд и оффер до 60 секунд в пределах этого окна. Lease и повторные захваты сохраняют исходные абсолютные дедлайны. Срок и владелец проверяются до фиксации результата. Сама фиксация транзакции может закончиться позже установленного срока.

Для диагностики сначала прочтите `GET /api/v1/requests/{id}` и `GET /api/v1/requests/{id}/assignment`. При известном ID назначения доступен `GET /api/v1/assignments/{assignment_id}`. HTTP 404 `assignment_not_found` означает отсутствие выдаваемого назначения. Состояние операции уточняют по записям `dispatch transition` при доступном уровне INFO и по подтверждённой строке БД. Сверяйте UUID заявки, ревизию, счётчик и код причины. Безусловно сбрасывать `dispatching → parsed` и повторять назначение с неизвестным результатом предыдущей операции нельзя.

В собственной изолированной тестовой БД выполните запрос через `psql -X` с правами чтения. Передайте UUID синтетической заявки параметром `-v request_id="$lat_fixture_request_id"`. Чтобы `psql` подставил параметр, передайте этот блок через стандартный ввод или файл.

```sql
BEGIN READ ONLY;
SELECT request_id, request_revision, status, attempt_count, last_error_code,
       deadline_at, cascade_deadline_at, updated_at, completed_at
FROM dispatch_operations
WHERE request_id = :'request_id'::uuid
ORDER BY request_revision DESC;
ROLLBACK;
```

Локальные вызовы МС5 для предложения, подтверждения с открытием SLA и эскалации выполняются в связанной транзакции МС2. Контролируемый отказ откатывает связанные изменения. Учебный обработчик записывает предложение в журнал. Политика внешней доставки и другие открытые задачи описаны в [интеграционном backlog](integration-backlog.md).

## Изолированные тесты

Для повторной контрольной проверки выполняйте команды из `app/` в проверенной рабочей копии с имеющимся Pixi-окружением и локальным Git. Offline discovery запускается в очищенном окружении, без `LAT_PROCESSING_TEST_DATABASE_URL` и настоящих dotenv:

```sh
lat_test_python="$PWD/.pixi/envs/default/bin/python"
test -x "$lat_test_python"
env -i PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin \
  "$lat_test_python" -B -m unittest discover -s tests -v
```

Для PostgreSQL-режима нужен собственный одноразовый кластер, база и роль `lat_processing_test`. Fixture принимает `postgresql+asyncpg` через Unix-сокет с абсолютным путём или loopback TCP с явно заданным портом. **Fixtures выполняют миграции, пишут и удаляют данные, создают и удаляют тестовые объекты схемы.** Использовать пользовательскую, демонстрационную или production-БД запрещено.

Перед запуском получите из собственного кластера ожидаемые идентификатор и версию сервера. Выполните в `psql` и из Python через SQLAlchemy с DSN fixture один и тот же запрос чтения. Сверьте полное совпадение обоих результатов с ожидаемой ролью, БД, версией и идентификатором одноразового кластера. При невозможности подтвердить идентичность остановитесь до миграций и тестов.

```sql
SELECT current_database(), current_user, current_setting('server_version'),
       system_identifier::text
FROM pg_control_system();
```

После сверки передайте только DSN fixture через переменную среды. Изолированные настройки тестов отключают dotenv при импорте приложения и используют отдельный синтетический URL для его штатного engine.

```sh
: "${LAT_PROCESSING_TEST_DATABASE_URL:?Укажите проверенный DSN одноразовой БД}"
env -i PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin \
  LAT_PROCESSING_TEST_DATABASE_URL="$LAT_PROCESSING_TEST_DATABASE_URL" \
  "$lat_test_python" -B -m unittest discover -s tests -v
```

В контрольном прогоне 5 декабря 2026 года оба теста безопасного журналирования прошли. После искусственного сбоя обработчика МС5 сохранённый результат оставался доступен через GET, повторный `/assign` вернул 409. [Сводка контрольного прогона](#profile-verification).
