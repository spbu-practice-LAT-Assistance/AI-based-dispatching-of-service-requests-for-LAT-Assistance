# PostgreSQL и инфраструктура демонстрационного MVP

MS1.2 · [Подзадача #11](https://github.com/spbu-practice-LAT-Assistance/AI-based-dispatching-of-service-requests-for-LAT-Assistance/issues/11) · [Родительская задача #5](https://github.com/spbu-practice-LAT-Assistance/AI-based-dispatching-of-service-requests-for-LAT-Assistance/issues/5)

> Здесь сохранены инфраструктурные инструкции этапа МС1. Для текущей учебной демонстрации следуйте [quickstart с Compose override](../quickstart.md). Прямой запуск базового Compose публикует порты без привязки к loopback. Демонстрационный override привязывает app, Prometheus и Grafana к loopback и убирает host-порты PostgreSQL и Redis. Используйте синтетические данные и держите интерфейсы в пределах локального стенда.

## Что запускается

Общая архитектура проекта предусматривает одно приложение FastAPI и общую БД. Состав реализованных компонентов в этой ветке описан в [архитектуре модуля 1](architecture.md). До MS1.2 приложение вызывало `Base.metadata.create_all` при каждом старте. Теперь схему обновляет отдельная команда Alembic. Штатная команда контейнера запускает Uvicorn. Перед стартом выполните `alembic current --check-heads` и проверьте `0011_dispatch_failure_code` на выбранной БД. Bootstrap запускается отдельно и только на пустой синтетической БД. Для разработки с перезагрузкой кода доступна прежняя задача Pixi `dev`.

| Сервис Compose | Назначение | Адрес внутри сети Compose | Порт хоста по умолчанию |
|---|---|---|---|
| `postgres` | PostgreSQL 16, данные в именованном томе `pgdata` | `postgres:5432` | 5432 |
| `redis` | Redis 7, проверка доступности командой PING | `redis:6379`, БД 0 | 6379 |
| `app` | FastAPI, OpenAPI, проверка готовности и метрики | `app:8000` | 8000 |
| `prometheus` | Опрос `app:8000/metrics` каждые 15 секунд | `prometheus:9090` | 9090 |
| `grafana` | Преднастроенный источник Prometheus, том `grafana_data` | `grafana:3000` | 3000 |

Compose проверяет PostgreSQL через `pg_isready` и Redis через `redis-cli ping` до запуска приложения. Healthcheck контейнера приложения обращается к HTTP `/health`. Имена сервисов служат DNS-именами; Compose формирует имена контейнеров в пределах проекта. Для действующего стенда сохраняйте его прежнее имя проекта Compose и каталог запуска, чтобы подключить прежние тома. Имя другого проекта создаёт отдельное пространство имён.

## Требования и Apple Silicon

Нужны запущенный Docker Engine и Docker Compose с поддержкой `up --wait`. Для первой сборки нужен доступ к реестрам образов и conda-forge. Для запуска через Compose установка Pixi на хост не требуется. Dockerfile использует Pixi 0.85.0 и `pixi install --locked`. На компьютере с ARM64 Docker выбирает `linux/arm64`, которому в Pixi соответствует `linux-aarch64`. Для x86-64 используется `linux-64`.

На Mac до изменения манифеста нативная сборка завершалась ошибкой `unsupported-platform`. Платформу добавили штатной командой `pixi workspace platform add --manifest-path app/pixi.toml linux-aarch64`. Для всех четырёх прежних платформ наборы URL пакетов в lock-файле сохранились. Эмуляция для штатной работы на Mac не требуется. Для отдельной проверки x86-сборки на Docker Desktop можно выполнить `docker build --platform linux/amd64 -t lat-ms12-amd64 app`.

Вместо плавающих `latest` для Pixi, Prometheus и Grafana закреплены digest проверенных многоплатформенных образов. Все три индекса содержат `linux/amd64` и `linux/arm64`. PostgreSQL и Redis сохраняют исходные теги веток `16-alpine` и `7-alpine`, поэтому их минорные обновления возможны при повторной загрузке. Сведения о проверенных версиях приведены ниже.

## Окружение и безопасность

Команды ниже выполняются из корня репозитория. Подготовьте локальный файл, сохранив уже существующий:

```sh
test -f .env || cp .env.example .env
git check-ignore .env
docker info --format '{{.ServerVersion}} {{.Architecture}}'
docker compose config --quiet
```

- `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` применяются образом PostgreSQL при инициализации пустого тома. Редактирование файла не меняет пароль ранее созданной роли. `DATABASE_URL` приложения и Alembic должна указывать на ту же БД и роль по схеме `postgresql+asyncpg`. Специальные символы в реквизитах URL кодируются. В `alembic.ini` реквизитов нет.
- В контейнере `DATABASE_URL` использует хост `postgres`, `REDIS_URL` — `redis`. При локальном запуске Pixi из `app/` настройки читают корневой `.env`; для процесса на хосте задайте адреса `127.0.0.1` и опубликованные порты. Переменные процесса имеют приоритет.
- Значения `.env.example` и настройки доступа Grafana демонстрационные. Для стенда задайте собственные реквизиты и ограничьте доступ к опубликованным портам. `GRAFANA_ADMIN_PASSWORD` задаёт начальный пароль Grafana при первом создании её данных. При переносе секретов используйте защищённый канал. Вывод `docker compose config` без `--quiet` может содержать подставленные значения.
- По умолчанию `DEBUG=false`, SQLAlchemy скрывает параметры запросов. Ошибка драйвера журналируется по классу. PostgreSQL настроен на краткие сообщения об ошибках и исключение значений связанных параметров из журнала запросов. При будущих изменениях используйте параметризованные запросы. Диагностика `/health` выдаёт только состояния и версию.
- При конфликте локальных портов задайте в `.env` только нужные `POSTGRES_PORT`, `REDIS_PORT`, `APP_PORT`, `PROMETHEUS_PORT` или `GRAFANA_PORT`. Например, `POSTGRES_PORT=55432` меняет только порт хоста. Для второго стенда используйте другое имя проекта (`docker compose -p ...`). Для независимого файла настроек передайте его как `--env-file` и укажите этот же путь в `LAT_ENV_FILE` для сервисов.

## Чистая или уже версионированная база

Для существующего стенда сначала установите, есть ли история Alembic. Для чистой БД или известной БД под управлением Alembic выполните:

```sh
docker compose build app
docker compose up -d --wait postgres redis
docker compose run --rm --no-deps app pixi run --locked alembic upgrade head
docker compose run --rm --no-deps app pixi run --locked alembic current --check-heads
docker compose up -d --wait
docker compose ps
```

Запускайте обновление схемы одним процессом на развёртывание. При ошибке миграции остановите развёртывание до выяснения причины. Текущий head описан в [документации миграций](database-migrations.md). Базовая ревизия MS1.2 `0001_service_requests` создаёт исходные 26 колонок, UUID с серверным default, JSONB, три именованных PostgreSQL ENUM, временные поля с часовым поясом, комментарии, первичный ключ и уникальность `external_id`. Индексы первичного и уникального ключей создаёт PostgreSQL. Находящаяся в БД `alembic_version` содержит текущую ревизию.

## Существующая база без истории Alembic

1. Уточните имя проекта, том и целевую БД. Выполните только чтение каталога. Следующие команды предполагают используемую проектом схему `public`. При другом `search_path` сначала согласуйте отображение схем.

   ```sh
   docker compose exec -T postgres sh -ec 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "\dt public.*"'
   ```

   Если есть `service_requests` без истории, остановитесь перед `upgrade`. Базовая ревизия при обнаружении существующей таблицы завершится с ошибкой до её создания. Если `alembic_version` уже существует, проверьте её содержимое и `alembic current`; пустая или неизвестная ревизия требует отдельного разбора.

2. Согласуйте окно без изменений схемы. Получите резервную копию в защищённом каталоге вне репозитория и проверьте возможность восстановления на отдельной БД. Например, в закрытом каталоге на хосте:

   ```sh
   umask 077
   review_dir=$(mktemp -d)
   docker compose exec -T postgres sh -ec 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$review_dir/before-alembic.dump"
   ```

3. Создайте **отдельную эталонную PostgreSQL** той же версии из пустого тома. В примере уникальное имя проекта, собственный файл окружения и отдельный порт хоста изолируют эталон. Перед миграцией убедитесь, что `DATABASE_URL` эталона указывает на сервис `postgres` в его собственной сети, а контейнеры используют те же версии PostgreSQL и `pg_dump`. Выполняйте шаги последовательно и при любой ошибке остановите процедуру.

   ```sh
   ref_project="lat-ref-$(date +%s)-$$"
   cp .env.example "$review_dir/reference.env"
   ref() {
     LAT_ENV_FILE="$review_dir/reference.env" POSTGRES_PORT=0 \
       docker compose -p "$ref_project" --env-file "$review_dir/reference.env" "$@"
   }
   ref build app
   ref up -d --wait postgres
   ref run --rm --no-deps app pixi run --locked alembic upgrade 0001_service_requests

   dump_public='pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --schema-only --no-owner --no-privileges --schema=public --exclude-table=public.alembic_version'
   ref exec -T postgres sh -ec "$dump_public" > "$review_dir/reference.sql"
   docker compose exec -T postgres sh -ec "$dump_public" > "$review_dir/existing.sql"
   sed '/^\\restrict /d; /^\\unrestrict /d' "$review_dir/reference.sql" > "$review_dir/reference.ddl"
   sed '/^\\restrict /d; /^\\unrestrict /d' "$review_dir/existing.sql" > "$review_dir/existing.ddl"
   diff -u "$review_dir/reference.ddl" "$review_dir/existing.ddl"
   ref stop
   ```

4. Обе команды дампа должны завершиться успешно. Пустой `diff` подтверждает совпадение сравниваемого DDL, включая значения и порядок ENUM, defaults, типы, nullable, ограничения и индексы. Удаляются только случайные служебные строки `pg_dump`. Владельцев, права доступа и объекты за пределами `public` проверяют отдельно. При расхождении сохраните diff, разберите его на копии БД и согласуйте отдельное исправление. На рабочей базе в таком случае не выполняют `stamp`, сброс или повторное создание таблиц.
5. Только после подтверждения соответствия, резервной копии и выбора правильной БД зафиксируйте **точный ID** базовой ревизии. Для будущих версий следующие миграции применяются отдельным `upgrade` после просмотра.

   ```sh
   docker compose run --rm --no-deps app pixi run --locked alembic stamp 0001_service_requests
   docker compose run --rm --no-deps app pixi run --locked alembic current
   docker compose run --rm --no-deps app pixi run --locked alembic upgrade head
   docker compose run --rm --no-deps app pixi run --locked alembic check
   docker compose up -d --wait
   ```

## Новые миграции

Разрабатывайте ревизии на отдельной БД с текущим `head`. После изменения ORM убедитесь, что новые модели импортируются при загрузке `migrations/env.py`. Alembic использует общие настройки, асинхронный engine и `Base.metadata`.

```sh
docker compose run --rm --no-deps app pixi run --locked alembic revision --autogenerate -m "describe schema change"
docker compose run --rm --no-deps app pixi run --locked alembic upgrade head
docker compose run --rm --no-deps app pixi run --locked alembic current --check-heads
docker compose run --rm --no-deps app pixi run --locked alembic check
```

Перед применением просмотрите новый файл в `app/migrations/versions/`, включая порядок обновления данных, изменения ENUM и ограничения. Каталог `app/` смонтирован в контейнер. `alembic check` сравнивает схему с metadata в пределах возможностей автогенерации; для перехода со старой схемы одного этого сравнения недостаточно. Проверяйте обновление и на чистой базе, и на тестовой копии предыдущей ревизии.

## Готовность, диагностика и сохранность

```sh
docker compose ps
docker compose exec -T postgres sh -ec 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
docker compose exec -T redis redis-cli ping
curl -i http://localhost:8000/health
curl -fsS -o /dev/null -w '%{http_code}\n' http://localhost:8000/docs
curl -fsS -o /dev/null -w '%{http_code}\n' http://localhost:8000/redoc
curl -fsS -o /dev/null -w '%{http_code}\n' http://localhost:8000/openapi.json
curl -fsS -o /dev/null -w '%{http_code}\n' http://localhost:8000/metrics
docker compose exec -T app pixi run --locked alembic current --check-heads
```

`/health` возвращает `200` и `status=ok`, если проходят `SELECT 1` и Redis `PING`. При недоступной зависимости ответ — `503`, `status=degraded`, отдельные флаги `database`, `redis` и прежнее поле `version`. Ревизия БД проверяется при штатном запуске контейнера. Prometheus показывает цель `lat-app` в `/targets`. В Grafana проверяйте источник `Prometheus` с внутренним адресом `http://prometheus:9090`.

Данные PostgreSQL переживают остановку или пересоздание контейнера при повторном подключении того же `pgdata`. Том Grafana сохраняет её локальное состояние. Для приостановки стенда используйте `docker compose stop`, перед продолжением подтвердите тот же volume, `system_identifier` и актуальный head, затем выполните `docker compose up -d --wait`. При замене старого образа пересоздайте app после проверки схемы. Сохранённая БД используется без повторного bootstrap. Тома не заменяют резервную копию.

### Повтор проверки на изолированном стенде

Пример для локального компьютера со свободными указанными портами. Файл окружения создаётся во временном каталоге из демонстрационного образца. Новый проект получает собственный `pgdata`. Все последующие команды выполняются через функцию `test_stack`.

```sh
test_dir=$(mktemp -d)
test_project="lat-test-$(date +%s)-$$"
cp .env.example "$test_dir/test.env"
cat >> "$test_dir/test.env" <<EOF
LAT_ENV_FILE=$test_dir/test.env
POSTGRES_PORT=55432
REDIS_PORT=56379
APP_PORT=58000
PROMETHEUS_PORT=59090
GRAFANA_PORT=53000
EOF
test_stack() { docker compose -p "$test_project" --env-file "$test_dir/test.env" "$@"; }
test_stack config --quiet
test_stack build app
test_stack up -d --wait postgres redis
test_stack run --rm --no-deps app pixi run --locked alembic upgrade head
test_stack run --rm --no-deps app pixi run --locked alembic check
test_stack up -d --wait
test_api=http://127.0.0.1:58000
curl -fsS -H 'Content-Type: application/json' -d '{"source_channel":"api","raw_text":"Учебная заявка","client_name":"Тестовый контакт","client_phone":"0000000000"}' "$test_api/api/v1/requests" > "$test_dir/created.json"
test_id=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["id"])' "$test_dir/created.json")
curl -fsS "$test_api/api/v1/requests/$test_id"
test_stack stop redis
curl -i "$test_api/health"
test_stack up -d --wait redis
test_stack stop postgres
curl -i "$test_api/health"
test_stack up -d --wait postgres
test_stack restart app
test_stack up -d --wait
curl -fsS "$test_api/api/v1/requests/$test_id"
test_stack stop
```

## Что проверено в MS1.2

Испытания начались на ветке `feature/5-module-1-reception` от `830a744`. Хост — macOS arm64, Docker Engine 29.5.2 (aarch64), Compose 5.1.4. В подключённом Docker Engine до испытаний не было контейнеров и именованных томов. Рабочую базу заказчика не обследовали. Испытания выполнялись на отдельном проекте Compose с тестовой БД и отдельной БД для имитации старой схемы.

| Проверка | Наблюдаемый результат |
|---|---|
| Конфигурация, сборка и запуск | `docker compose config --quiet` прошёл. Исходная нативная сборка воспроизвела ошибку платформы. После изменения lock-файла собраны образы приложения `linux/arm64` и `linux/amd64`. Все пять сервисов запущены на ARM64. |
| PostgreSQL и Redis | PostgreSQL 16.16 принял соединение, Redis 7.4.12 вернул `PONG`. Для пустой базы подтверждено отсутствие таблиц до первой миграции. |
| Миграции | `upgrade head` выполнился, `current --check-heads` вернул `0001_service_requests (head)`, `alembic check` сообщил `No new upgrade operations detected`. |
| Копия старой схемы | В отдельной тестовой БД `create_all` создал прежнюю таблицу с синтетической записью. Прямой `upgrade` был отклонён. Сравнение дампов схемы эталона и копии прошло без различий. Только затем выполнен `stamp 0001_service_requests`. Ревизия и ORM проверены, прежняя строка сохранилась. |
| HTTP и мониторинг | `/health`, `/docs`, `/redoc`, `/openapi.json`, `/metrics` вернули 200. Цель Prometheus 3.16.0 получила статус UP. Проверка источника из Grafana 13.3.2 вернула OK. |
| Ошибки зависимостей | При остановленном Redis получен 503 с `database=true, redis=false`. При остановленном PostgreSQL получен 503 с `database=false, redis=true`. После восстановления получен 200. |
| Заявки и перезапуск | Синтетический POST вернул 201, GET — 200. Повтор уникального внешнего ID сохранил действующий ответ 500. После остановки и запуска PostgreSQL на прежнем томе и перезапуска FastAPI GET вернул исходные UUID и внешний ID. |
| Итоговая конфигурация Alembic | На существующем тестовом стенде повторно проверены `current --check-heads` и `check`. Офлайн-команда с `--sql` сформировала DDL базовой ревизии. `revision --autogenerate` сработала в отдельном временном каталоге контейнера без добавления файла в репозиторий. |
| Проверка журналов | В журналах тестовых FastAPI и PostgreSQL отсутствовали проверенные маркеры текста, имени, телефона и строки подключения. PostgreSQL подтвердил `log_error_verbosity=terse` и нулевую длину журнала параметров, включая сообщения об ошибках. После ошибочного повтора в тестовой таблице осталась одна строка с проверяемым внешним ID. |

Сборка x86-64 проверена средствами Docker Desktop на ARM-хосте. Запуск стека на физическом x86-64 сервере заказчика, его сетевые ограничения, данные и реквизиты остаются отдельной проверкой развёртывания. Процедура резервного копирования и восстановления реального стенда описана для оператора.
