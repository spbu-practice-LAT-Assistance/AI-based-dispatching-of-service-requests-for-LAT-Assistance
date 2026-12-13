# Запуск и демонстрация модуля 1

Issue #17 · руководство MS1.8.3 и проверки MS1.8.4a–c · учебная демонстрация 12 декабря 2026 года

> Исторический сценарий проверки самостоятельного модуля 1. Для запуска текущего приложения используйте [интеграционный quickstart](../quickstart.md).

Модуль 1 регистрирует и уточняет заявки, извлекает факты и проверяет готовность текущей ревизии. Профиль MVP — городская эвакуация. Основной режим демонстрации — локальный Mock. На архивном этапе модуль 2 ещё не был подключён. MS1.8.4a подтвердил восемь REST-операций и сценарии A–G на отдельном учебном Compose-стенде с PostgreSQL 16.16 и проверенным локальным ARM64-образом приложения. Результаты и пределы проверки приведены ниже. [Архитектура](architecture.md) · [Проект контракта передачи](module2-handoff.md) · [Статус проверки сценариев](#статус-проверки-сценариев)

> Команды, коды ответа и сценарии A–G ниже относятся к архивному стенду МС1. Для показа текущего интегрированного приложения используйте [общий quickstart](../quickstart.md#integration-demo), где `/assign` запускает подбор по готовой карточке.

## Окружение

- **Docker Compose.** Нужны локальный Docker Engine и Compose с поддержкой `up --wait`, доступные образы и свободные порты. Dockerfile включает Pixi 0.85.0, зафиксированный по digest, поэтому Pixi на хосте для этого пути не нужен. Образ приложения рассчитан на Linux ARM64 и AMD64, включая Docker Desktop на Apple Silicon и x86-64. Первичная сборка может потребовать доступа к реестрам и conda-forge. Для изолированной проверки заранее проверьте, какие образы и зависимости есть локально.
- **Локальный FastAPI.** Нужны Pixi, доступные учебные PostgreSQL и Redis, а также `DATABASE_URL`, `REDIS_URL` и явный `NLP_PROVIDER=mock`. Манифест фиксирует Python `3.12.*`, lock-файл — зависимости для `osx-arm64`, `osx-64`, `linux-aarch64`, `linux-64`, `win-64`. Приведённые команды рассчитаны на macOS/Linux с bash или zsh.
- **Клиент API.** В примерах нужны `curl` и `jq`. Для сценария F также нужен `uuidgen`. В Swagger можно выполнить те же запросы, копируя UUID и актуальную ревизию из ответов.

Compose использует теги `postgres:16-alpine` и `redis:7-alpine`. PostgreSQL 16.16 — версия сохранённой регрессии, а не обязательный отдельный тег. [Требования инфраструктуры](infrastructure.md#требования-и-apple-silicon) · [Compose](../../docker-compose.yml) · [Pixi](../../app/pixi.toml) · [Lock-файл](../../app/pixi.lock)

## Отдельный учебный стенд через Compose

Выполняйте из корня учебной копии репозитория на локальном Docker Engine. Имя проекта, env-файл и порты фиксируются на всю сессию. `--env-file` используется для подстановки в Compose, `LAT_ENV_FILE` передаёт тот же файл приложению. Параметр `-f` выбирает штатный Compose-файл без локального override. Уникальное имя проекта отделяет сеть, контейнеры и тома `pgdata` и `grafana_data` от других стендов.

Каталог `app/` монтируется в контейнер. Проверьте, что в нём нет `.env`. Для учебной копии используйте проверенный `git archive HEAD` без локальных файлов. Существующий корневой `.env` не меняйте. В архиве нет `.git`, поэтому проверку `git check-ignore --no-index .env .env.demo.local` выполните отдельно в исходном репозитории. Ниже используется отдельная закрытая копия шаблона. Синтетические реквизиты подходят только для локального стенда.

```sh
test -r .env.example && test -f docker-compose.yml || exit 1
test ! -e app/.env && test ! -L app/.env || exit 1
lat_docker_bin=$(command -v docker) || exit 1
lat_docker_host=$("$lat_docker_bin" context inspect --format '{{.Endpoints.docker.Host}}') || exit 1
case "$lat_docker_host" in unix:///*) ;; *) exit 1 ;; esac
test -S "${lat_docker_host#unix://}" || exit 1
lat_demo_dir=$(umask 077 && mktemp -d "${TMPDIR:-/tmp}/lat-demo.XXXXXXXX") || exit 1
lat_demo_suffix=$(printf '%s' "${lat_demo_dir##*.}" | tr '[:upper:]' '[:lower:]')
lat_demo_project="lat-demo-$lat_demo_suffix"
lat_demo_env="$lat_demo_dir/.env.demo.local"
mkdir -m 700 "$lat_demo_dir/home" "$lat_demo_dir/docker-config" || exit 1
(umask 077 && awk '
  !/^(NLP_PROVIDER|GIGACHAT_AUTH_KEY)=/ { print }
  END { print "NLP_PROVIDER=mock"; print "GIGACHAT_AUTH_KEY=" }
' .env.example > "$lat_demo_env") || exit 1
if test -x /Applications/Docker.app/Contents/Resources/cli-plugins/docker-compose; then
  printf '%s\n' '{"cliPluginsExtraDirs":["/Applications/Docker.app/Contents/Resources/cli-plugins"]}' \
    > "$lat_demo_dir/docker-config/config.json"
fi
printf 'Учебный проект: %s\nФайл настроек: %s\n' "$lat_demo_project" "$lat_demo_env"

lat_docker() {
  env -i PATH=/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin \
    HOME="${lat_demo_dir:?}/home" DOCKER_CONFIG="$lat_demo_dir/docker-config" \
    "$lat_docker_bin" --host "${lat_docker_host:?}" "$@"
}

lat_compose() {
  env -i PATH=/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin \
    HOME="${lat_demo_dir:?}/home" DOCKER_CONFIG="$lat_demo_dir/docker-config" LAT_ENV_FILE="${lat_demo_env:?}" \
    POSTGRES_PORT=127.0.0.1:55432 REDIS_PORT=127.0.0.1:56379 \
    APP_PORT=127.0.0.1:58000 PROMETHEUS_PORT=127.0.0.1:59090 \
    GRAFANA_PORT=127.0.0.1:53000 \
    "$lat_docker_bin" --host "${lat_docker_host:?}" compose -f docker-compose.yml -p "${lat_demo_project:?}" \
      --env-file "$lat_demo_env" "$@"
}
lat_docker version --format '{{.Server.Version}} {{.Server.Arch}}' || exit 1
lat_docker compose version --short || exit 1
```

Дочерние процессы получают только указанные переменные. Унаследованные параметры Docker, Compose, прокси, БД и GigaChat исключены. На Linux с Compose в пользовательском каталоге укажите каталог установленного плагина через `cliPluginsExtraDirs` во временном `config.json`. Переменные портов подставляются перед внутренним портом сервиса. Например, `APP_PORT=127.0.0.1:58000` даёт привязку `127.0.0.1:58000:8000`. При конфликте выберите свободные порты в одной функции и обновите адреса клиентов до запуска. Контейнеры по-прежнему используют `postgres:5432` и `redis:6379`. Не выводите подставленную конфигурацию. [Окружение и порты](infrastructure.md#окружение-и-безопасность)

```sh
lat_compose config --quiet || exit 1
lat_compose build app || exit 1
lat_compose up -d --wait --no-build --pull never postgres redis || exit 1
lat_compose run --pull never --rm --no-deps app pixi run --locked alembic upgrade head || exit 1
lat_compose run --pull never --rm --no-deps app pixi run --locked alembic current --check-heads || exit 1
lat_compose up -d --wait --no-build --pull never || exit 1
lat_compose ps
```

Последовательность проверяет конфигурацию, собирает образ, запускает PostgreSQL и Redis, применяет и проверяет миграции, затем запускает API и мониторинг. На проверяемом HEAD ожидается `0002_module1_models (head)`. Контейнер приложения сам проверяет актуальность схемы перед запуском, миграции применяются отдельной командой.

**Прогон без загрузок.** Перед стартом проверьте все ссылки на образы через локальный `lat_docker image inspect`. Сборка всё равно может обратиться к реестрам и conda-forge. Если загрузки недопустимы, используйте проверенный локальный образ приложения через временный override с `image` и `pull_policy: never`, пропустите сборку и сохраняйте `--no-build --pull never` на запуске. Сверьте Dockerfile, архитектуру, манифест и lock-файл, состав установленного Pixi-окружения и путь монтируемого кода. При отсутствии подтверждённого образа остановитесь до запуска.

**Существующий версионированный стенд.** Используйте эту последовательность только для подтверждённой учебной БД. Сначала сверьте имя проекта, том, цель подключения и `alembic current` без вывода URL. Для старой схемы `create_all` без истории Alembic сначала нужны резервная копия и сравнение DDL с базовой ревизией. Прямой `upgrade head` и произвольный `stamp` для такой схемы не подходят. [Процедура для старой БД](infrastructure.md#существующая-база-без-истории-alembic) · [Текущая цепочка миграций](database-migrations.md)

## FastAPI на хосте через Pixi

Альтернативный путь с PostgreSQL и Redis из того же учебного проекта. Из корня после подготовки функции `lat_compose` запустите только зависимости. Pydantic загружает корневой `.env`, затем `.env` из текущей директории. Используйте учебную копию без обоих файлов. Переменные процесса имеют приоритет над значениями файлов, затем используются defaults. В отдельном терминале подставьте опубликованные порты именно проверенных учебных сервисов.

```sh
lat_compose config --quiet || exit 1
lat_compose up -d --wait --no-build --pull never postgres redis || exit 1
lat_compose ps
```

Из корня этой же учебной копии. URL ниже относятся только к шаблонным учебным реквизитам и портам предыдущего блока.

```sh
test ! -e .env && test ! -L .env && test ! -e app/.env && test ! -L app/.env || exit 1
cd app || exit 1
pixi install --locked || exit 1
export DATABASE_URL='postgresql+asyncpg://your_user:your_password@127.0.0.1:55432/lat_assistance'
export REDIS_URL='redis://127.0.0.1:56379/0'
export NLP_PROVIDER=mock
pixi run --locked alembic upgrade head || exit 1
pixi run --locked alembic current --check-heads || exit 1
pixi run --locked uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

Задачи `pixi run --locked dev` и `pixi run --locked start` запускают этот же ASGI entry point на `0.0.0.0:8000`, первая включает автоперезагрузку. Команда выше выбирает loopback для демонстрации на хосте. Для запуска без перезагрузки уберите `--reload`. DNS-имена Compose применяются внутри сети контейнеров. [Локальное окружение](infrastructure.md#окружение-и-безопасность) · [Точка входа](../../app/main.py)

## Проверка доступности

| Интерфейс | Штатный порт | Отдельный учебный Compose |
| --- | --- | --- |
| Swagger `/docs`, ReDoc `/redoc`, OpenAPI `/openapi.json` | 8000 | 58000 |
| `/health`, `/metrics` | 8000 | 58000 |
| Prometheus, в том числе `/targets` | 9090 | 59090 |
| Grafana, источник `Prometheus` | 3000 | 53000 |
| PostgreSQL, Redis | 5432, 6379 | 55432, 56379 |

В клиентском терминале выберите один базовый URL. Первая строка подходит для учебного Compose. Для FastAPI на хосте укажите `http://127.0.0.1:8000`.

```sh
lat_api=http://127.0.0.1:58000
curl -q --noproxy '*' -sS -i "$lat_api/health"
curl -q --noproxy '*' -fsS "$lat_api/openapi.json" | jq -e '.paths | has("/api/v1/requests")'
```

При HTTP 200 `/health` возвращает `{"status":"ok","database":true,"redis":true,"version":"0.1.0"}`. При недоступности любой зависимости ожидается HTTP 503, `status="degraded"` и соответствующий флаг `false`. Проверка охватывает `SELECT 1` в PostgreSQL и Redis `PING`. Prometheus опрашивает технические HTTP-метрики. Grafana получает источник данных, а готовые SLA-дашборды отсутствуют. Качество NLP, доступ к GigaChat и готовность модуля 2 проверяются отдельно. [Диагностика инфраструктуры](infrastructure.md#готовность-диагностика-и-сохранность)

## Mock для демонстрации

`NLP_PROVIDER=mock` — default приложения и шаблона Compose. Фабрика выбирает детерминированный `MockNLPAdapter` без ключа и сетевого NLP-вызова. Ограниченные шаблоны и словари подходят для разработки, тестов и повторяемого показа. Полнота и семантика извлечения отличаются от GigaChat. При отсутствии текста или пригодного фрагмента после минимизации обработка проходит по структурированным полям без создания адаптера. В сценарии B извлечение видно в `parsed_data.provider` и в полях результата. [Адаптеры и выбор провайдера](nlp-adapters.md)

## Опциональная настройка GigaChat

Для основного показа оставьте Mock. Настройки ниже сверены по локальному коду. Реальный smoke планируется отдельно после разрешения, проверки доступа, TLS, бюджета вызовов и согласования синтетического входа.

| Переменная | Код по умолчанию | Что задать для своего доступа |
| --- | --- | --- |
| `NLP_PROVIDER` | `mock` | `gigachat` только для отдельного запуска |
| `GIGACHAT_AUTH_KEY` | Отсутствует | Выданный ключ авторизации без префикса `Basic`, который добавляет адаптер |
| `GIGACHAT_SCOPE` | `GIGACHAT_API_PERS` | Один из `GIGACHAT_API_PERS`, `GIGACHAT_API_B2B`, `GIGACHAT_API_CORP` согласно типу ключа |
| `GIGACHAT_MODEL` | `GigaChat-2-Max` | Модель, доступная для данного аккаунта. Сохранённый эксперимент использовал `GigaChat-2-Max`. |
| `GIGACHAT_TIMEOUT_SECONDS` | `20` | Число больше 0 и не больше 120, общий бюджет включая OAuth и возможный повтор. Тайм-аут соединения до 5 секунд. |
| `GIGACHAT_BASE_URL` | `https://api.giga.chat` | Разрешён этот адрес или вариант с `/v1`. Генерация идёт в `/v1/chat/completions`. |
| `GIGACHAT_AUTH_URL` | `https://ngw.devices.sberbank.ru:9443/api/v2/oauth` | Код принимает только этот адрес. |
| `GIGACHAT_CA_BUNDLE` | Пусто | При необходимости путь к проверенному доверенному PEM-файлу вне репозитория |

Шаблон `.env.example` задаёт `GIGACHAT_API_B2B` и `GigaChat-2`. Это значения демонстрационного файла, которые перекрывают defaults при его загрузке. Ни модель, ни scope из шаблона не гарантируют доступ. Адаптер использует стандартный TLS-контекст, при необходимости дополняя его доверенным CA. Редиректы отключены. `verify=False` не поддерживается как способ настройки. Для контейнера путь к CA должен существовать **внутри** контейнера, например при отдельном read-only mount. Штатный Compose не монтирует произвольный CA с хоста. Пример согласуемого override приведён в профильной инструкции. [Настройки и TLS](nlp-adapters.md#tls-и-минимизация) · [Код настроек](../../app/nlp_config.py) · [Транспорт](../../app/services/gigachat.py)

### Безопасный ввод и smoke

Пример для отдельного интерактивного **zsh** из `app/` в учебной копии без dotenv. Сначала задайте в этом терминале согласованные несекретные `GIGACHAT_SCOPE` и `GIGACHAT_MODEL`. При необходимости экспортируйте `GIGACHAT_CA_BUNDLE` с проверенным путём. Ввод ключа не отображается и не попадает в командную строку. Трассировку `set -x` держите выключенной. Запускайте блок только после разрешения внешнего вызова.

```zsh
(
  set +x
  : "${GIGACHAT_SCOPE:?Укажите scope своего доступа}" "${GIGACHAT_MODEL:?Укажите разрешённую модель}"
  export GIGACHAT_SCOPE GIGACHAT_MODEL
  IFS= read -r -s 'GIGACHAT_AUTH_KEY?Ключ GigaChat: ' || exit 1
  printf '\n'
  test -n "$GIGACHAT_AUTH_KEY" || exit 1
  export GIGACHAT_AUTH_KEY NLP_PROVIDER=gigachat
  pixi run --locked python -B -m services.gigachat_smoke --diagnose
  lat_smoke_rc=$?
  unset GIGACHAT_AUTH_KEY
  exit "$lat_smoke_rc"
)
```

Ключ из блока не остаётся в родительской оболочке. Если переменная была задана отдельно в текущем терминале, выполните `unset GIGACHAT_AUTH_KEY`. Ключи, OAuth-токены и сырые ответы не включайте в логи, Git или презентацию.

Smoke использует один встроенный текст «После ДТП нужен эвакуатор. Колёса не заблокированы.» и не принимает пользовательскую заявку. Одна логическая попытка включает OAuth и генерацию. Допускается одно обновление токена с повтором генерации после HTTP 401. Успех проверяет `towing`, `accident`, `wheels_locked=false` и метаданные результата. Код выхода 1 означает ошибку, 2 — несоответствие извлечения. `--diagnose` даёт безопасные коды и структурированные признаки без сырого тела ответа, цитат и секретов. Внешний Evaluation для smoke не используется. Автоматического fallback на Mock нет. [Smoke-интерфейс](../../app/services/gigachat_smoke.py) · [Подробная диагностика](nlp-adapters.md#диагностика-ручного-запуска)

| Наблюдаемый код или диагностика | Первая проверка |
| --- | --- |
| `nlp_configuration_error`, в том числе TLS | Выбор провайдера, наличие ключа без вывода значения, согласованный scope и модель, точные URL, тайм-аут и доступ к PEM. Ошибка TLS может не иметь отдельного кода. |
| `oauth_http_error`, `generation_http_error` | Проверить, на каком этапе произошёл сбой, и безопасный `http_status`. Отказ доступа, некорректный запрос и недоступность различаются по коду адаптера. |
| `provider_timeout`, `provider_unavailable` | Проверить бюджет времени и доступность. Например, `429` и `5xx` могут дать `provider_unavailable`. Повторы требуют согласованного лимита. |
| `invalid_nlp_result`, например `invalid_json`, `schema_violation` | Проверить код и сохранённую диагностику. Для отладки структуры использовать локальные транспортные заглушки. |
| `evidence_missing`, `evidence_quote_not_found` и другие ошибки evidence | Проверить форму и совпадение цитаты с подготовленным текстом на синтетическом примере. Проверку evidence сохранять включённой. |
| `invalid_nlp_result` с `sensitive_data` | Остановить внешний прогон, изучить только категорию, этап и путь без публикации ответа. `sensitive_response` — причина остановки внешней оценки, а не код REST. |

## REST API и синтетические сценарии

Базовый путь — `/api/v1/requests`. В путях `{id}` — UUID из ответа создания. В примерах ниже `jq` выводит фрагменты ответа. UUID, ревизии после уточнений, время и счётчики берутся из текущего стенда. [Полный REST-контракт и ошибки](reception-api.md)

| Операция | Вход и назначение | Ожидаемый успех или штатный ответ | Ошибки и условия |
| --- | --- | --- | --- |
| `POST /api/v1/requests` | JSON с `source_channel` и хотя бы одним непустым из `raw_text`, `service_type`, `issue_type`, `issue_description`. Регистрирует карточку. | 201 · `id`, `status=new`, `revision=1`, `validated_revision=null` | 422 при ошибке входа или `customer_not_found`, 409 `external_id_conflict`. [Создание](reception-api.md#создание) |
| `GET /api/v1/requests` | Тела нет. Необязательны `status`, `priority`, `source_channel`, `page` (от 1, default 1), `size` (1–100, default 20). | 200 · `items`, `total` для фильтра, `page`, `size` | 422 при неверном фильтре или пагинации, 500 `invalid_response` при повреждённом результате в карточке. [Список](reception-api.md) |
| `GET /api/v1/requests/stats/summary` | Тела и обязательных параметров нет. Возвращает общие счётчики. | 200 · `total_requests`, `by_status`, `by_priority` | Возможен 500 при сбое БД. Набор ключей и значения зависят от записей. [Статистика](reception-api.md) |
| `GET /api/v1/requests/{id}` | UUID, тела нет. Возвращает карточку. | 200 · `id`, `status`, ревизии и публичные поля | 404 для отсутствующей карточки, 422 для неверного UUID, 500 `invalid_response` при повреждённом результате. [Карточка](reception-api.md) |
| `PATCH /api/v1/requests/{id}` | UUID и JSON изменяемых полей. `expected_revision` необязательна по схеме, в примере берётся из GET. | 200 · содержательное изменение повышает `revision`, очищает прежнюю готовность и возвращает `new` | 404, 422 при невалидном входе, `invalid_request_input` или `customer_not_found`, 409 `revision_conflict`, `request_not_editable` или `operator_confirmed_conflict`. Прямой записи статуса нет. [Уточнение](reception-api.md#уточнение-отмена-и-история) |
| `DELETE /api/v1/requests/{id}` | UUID, тела нет. Логическая отмена до передачи. | 200 · `status=cancelled`. Повтор возвращает отменённую карточку. | 404, 422 при неверном UUID, 409 `request_not_cancellable` при неподходящем статусе или назначении. [Отмена](reception-api.md#уточнение-отмена-и-история) |
| `POST /api/v1/requests/{id}/parse` | UUID, тела нет. Отдельный разбор и проверка. | 200 · `parsed` или `needs_clarification`, `validated_revision`, `missing_fields`, `blocking_reasons` | 404 `request_not_found`, 422 для неверного UUID, 409 при конфликте попытки или состояния, 502 при невалидном результате NLP или обработки, 503 при сбое провайдера, конфигурации или хранилища. [Разбор](reception-api.md#разбор-и-проверка-готовности) |
| `POST /api/v1/requests/{id}/assign` | UUID, тела нет. Закрытая публичная граница назначения. | 409 · `{"detail":"request_not_ready"}` в том числе для готовой карточки | 409 `dispatch_already_started` для уже переданной или назначенной, 404 для отсутствующей, 422 для неверного UUID, общий 500 при `DBAPIError`. [Допуск](reception-api.md#допуск-к-диспетчеризации) |

### Подготовка клиента

Выполняйте примеры в отдельной сессии bash или zsh. Для полного прогона используйте порядок A–G. Для короткого показа достаточно подготовки клиента и сценариев C и G. Переменная `lat_api` должна указывать на **ваш** учебный стенд. Функция ниже печатает HTTP-код в stderr, тело оставляет доступным и возвращает ошибку при неожиданном коде. `|| exit 1` останавливает только эту учебную оболочку. При использовании Swagger выполняйте те же операции и проверяйте приведённые фрагменты.

```sh
: "${lat_api:?Задайте адрес учебного API из предыдущего раздела}"
lat_port=${lat_api#http://127.0.0.1:}
case "$lat_port" in ''|*[!0-9]*|??????*) exit 1 ;; esac
test "$lat_port" -gt 0 && test "$lat_port" -le 65535 || exit 1
command -v curl >/dev/null && command -v jq >/dev/null || exit 1
set -o pipefail

lat_http() {
  local lat_expected="$1" lat_response lat_code
  shift
  lat_response=$(curl -q --noproxy '*' -sS -w '\n%{http_code}' "$@") || return 1
  lat_code=${lat_response##*$'\n'}
  printf 'HTTP %s\n' "$lat_code" >&2
  printf '%s\n' "${lat_response%$'\n'*}"
  test "$lat_code" = "$lat_expected"
}

lat_create() {
  lat_http 201 -H 'Content-Type: application/json' -d "$1" "$lat_api/api/v1/requests"
}

lat_get() {
  lat_http 200 "$lat_api/api/v1/requests/$1"
}

lat_parse() {
  lat_http 200 -X POST "$lat_api/api/v1/requests/$1/parse"
}

lat_id() { jq -er '.id | strings | select(length > 0)'; }
lat_ready() {
  jq -e 'select(.status == "parsed" and .validated_revision == .revision
    and .missing_fields == [] and .blocking_reasons == [])
    | {id,status,revision,validated_revision,missing_fields,blocking_reasons,parsed_data}'
}

lat_full=$(cat <<'JSON'
{
  "source_channel": "api",
  "service_type": "towing",
  "city": "Учебноград",
  "location_address": "Учебный проезд, 7",
  "destination_address": "Учебный бокс Маяк",
  "vehicle_category": "passenger_car",
  "execution_conditions": {"wheels_locked": false, "access_restricted": false},
  "equipment_requirements": []
}
JSON
)
```

### A. Полная структурированная заявка

```sh
lat_a=$(lat_create "$lat_full") || exit 1
lat_a_id=$(printf '%s\n' "$lat_a" | lat_id) || exit 1
printf '%s\n' "$lat_a" | jq -e 'select(.status=="new" and .revision==1 and .validated_revision==null)
  | {id,status,revision,validated_revision}' || exit 1
lat_parse "$lat_a_id" | lat_ready | jq -e 'select(.parsed_data==null)' || exit 1
lat_get "$lat_a_id" | lat_ready || exit 1
```

Ожидается HTTP 201 для новой карточки, затем 200 для разбора и GET. После `/parse` готова текущая ревизия, оба списка диагностики пусты, `parsed_data=null`. Это структурированный путь без создания NLP-адаптера.

### B. Реальное извлечение Mock

В этой заявке город и услуга берутся из текста. Адреса, категория, условия и оборудование остаются структурированными. Пример адресов учебный, а название города подобрано из словаря Mock.

```sh
lat_b_body=$(printf '%s\n' "$lat_full" | jq -c 'del(.service_type,.city)
  | .raw_text="Казань. После ДТП нужен эвакуатор."') || exit 1
lat_b_id=$(lat_create "$lat_b_body" | lat_id) || exit 1
lat_parse "$lat_b_id" | jq -e 'select(.parsed_data.provider=="mock"
  and .parsed_data.input_revision==.revision and .service_type=="towing"
  and .city=="Казань" and .issue_type=="accident"
  and .parsed_data.fields.service_type=="towing" and .parsed_data.fields.city=="Казань"
  and .parsed_data.fields.issue_type=="accident")' | lat_ready || exit 1
```

Ожидается HTTP 200 и `parsed`, без пропусков и блокеров. Mock извлекает `towing`, `Казань`, `accident` и описание причины по совпавшему тексту. Оба адреса, категория ТС и условия в этом примере не извлекаются. В публичной проекции v1 есть разрешённые `parsed_data.fields`, провайдер и ревизия входа. Evidence остаётся внутренним. Итоговую готовность определяет валидатор после слияния.

### C. Неполная заявка и уточнение

```sh
lat_c_body=$(printf '%s\n' "$lat_full" | jq -c 'del(.destination_address)') || exit 1
lat_c=$(lat_create "$lat_c_body") || exit 1
lat_c_id=$(printf '%s\n' "$lat_c" | lat_id) || exit 1
printf '%s\n' "$lat_c" | jq -e 'select(.status=="new") | {id,status,revision}' || exit 1

lat_parse "$lat_c_id" | jq -e 'select(.status=="needs_clarification"
  and .missing_fields==["destination_location"]
  and any(.blocking_reasons[]; .code=="missing_field" and (.paths | index("destination_address"))))
  | {status,revision,validated_revision,missing_fields,blocking_reasons}' || exit 1
lat_http 409 -X POST "$lat_api/api/v1/requests/$lat_c_id/assign" |
  jq -e 'select(.detail=="request_not_ready")' || exit 1

lat_old_revision=$(lat_get "$lat_c_id" | jq -er '.revision | numbers') || exit 1
lat_patch=$(jq -nc --argjson rev "$lat_old_revision" \
  '{expected_revision:$rev,destination_address:"Учебный бокс Маяк"}') || exit 1
lat_http 200 -X PATCH -H 'Content-Type: application/json' -d "$lat_patch" \
  "$lat_api/api/v1/requests/$lat_c_id" | jq -e --argjson rev "$lat_old_revision" \
  'select(.status=="new" and .revision==($rev+1) and .validated_revision==null
  and .parsed_data==null and .missing_fields==null and .blocking_reasons==null)
  | {status,revision,validated_revision,missing_fields,blocking_reasons}' || exit 1
lat_parse "$lat_c_id" | lat_ready || exit 1
```

После 201 отдельный разбор возвращает 200 и `needs_clarification`. Публичная причина `missing_field` содержит пути `destination_address`, `destination_lat`, `destination_lon`. После PATCH заявка переходит в `new`, старое решение очищается, новый `/parse` проверяет повышенную ревизию и даёт `parsed`. Сохраните `lat_patch` для проверки устаревшей ревизии в F.

### D. Защищённое объединение

```sh
lat_d_body=$(printf '%s\n' "$lat_full" | jq -c '.raw_text="Казань. Нужен эвакуатор."') || exit 1
lat_d_id=$(lat_create "$lat_d_body" | lat_id) || exit 1
lat_parse "$lat_d_id" | jq -e 'select(.status=="needs_clarification" and .city=="Учебноград"
  and .parsed_data.provider=="mock" and .parsed_data.fields.city=="Казань"
  and .missing_fields==[]
  and any(.blocking_reasons[]; .code=="blocking_conflict" and .paths==["city"]))
  | {city,status,missing_fields,blocking_reasons,nlp_city:.parsed_data.fields.city}' || exit 1
```

Ожидается 200. При `structured > nlp` карточка сохраняет Учебноград. Извлечённая Казань видна в проекции NLP, противоречие по городу блокирует готовность даже при пустом `missing_fields`. Во внутренней модели `operator_confirmed > structured > nlp`, отдельной публичной операции подтверждения оператором пока нет. [Приоритеты и конфликты](normalization-validation.md#конфликты)

### E. Заблокированные колёса

```sh
lat_e1_body=$(printf '%s\n' "$lat_full" | jq -c '.execution_conditions.wheels_locked=true
  | del(.equipment_requirements)') || exit 1
lat_e1_id=$(lat_create "$lat_e1_body" | lat_id) || exit 1
lat_parse "$lat_e1_id" | jq -e 'select(.status=="needs_clarification"
  and .missing_fields==["equipment_requirements"]
  and any(.blocking_reasons[]; .code=="missing_field" and .paths==["equipment_requirements"]))
  | {status,missing_fields,blocking_reasons}' || exit 1

lat_e2_body=$(printf '%s\n' "$lat_e1_body" | jq -c '.equipment_requirements=["wheel_dollies"]') || exit 1
lat_e2_id=$(lat_create "$lat_e2_body" | lat_id) || exit 1
lat_parse "$lat_e2_id" | lat_ready || exit 1
```

В E1 нет заданного оборудования, ожидается 200 с указанным пропуском. В E2 подкатные тележки заданы явно, доступ свободен и других препятствий нет, поэтому ожидается 200 с `parsed`. Требование заявки предстоит сопоставлять с фактическим оснащением исполнителя. Код `wheel_dollies` сам по себе не разрешает ограничения доступа или другие препятствия. [Условия и оборудование](normalization-validation.md#условия-оборудование-и-источники)

### Список, статистика и отмена

```sh
lat_http 200 --get "$lat_api/api/v1/requests" \
  --data-urlencode 'status=parsed' --data-urlencode 'priority=medium' \
  --data-urlencode 'source_channel=api' --data-urlencode 'page=1' --data-urlencode 'size=5' |
  jq -e 'select(.page==1 and .size==5) | {total,page,size,items:[.items[] | {id,status}]}' || exit 1
lat_get "$lat_a_id" | jq '{id,status,revision,validated_revision}' || exit 1
lat_http 200 "$lat_api/api/v1/requests/stats/summary" |
  jq -e 'select((.total_requests|type)=="number" and
    (.by_status|type)=="object" and (.by_priority|type)=="object")
    | {total_requests,by_status,by_priority}' || exit 1

lat_cancel_id=$(lat_create "$lat_full" | lat_id) || exit 1
lat_http 200 -X DELETE "$lat_api/api/v1/requests/$lat_cancel_id" |
  jq -e 'select(.status=="cancelled") | {id,status,revision}' || exit 1
lat_get "$lat_cancel_id" | jq -e 'select(.status=="cancelled") | {id,status}' || exit 1
lat_http 200 -X DELETE "$lat_api/api/v1/requests/$lat_cancel_id" |
  jq -e 'select(.status=="cancelled") | {id,status}' || exit 1
```

Статистика зависит от наполнения базы. Логическая отмена сохраняет карточку. Сравните счётчики до создания и после отмены при отсутствии параллельных записей. Количество добавленных заявок от отмены не уменьшается.

### F. Ошибки и защита REST

| Проверка | Ожидаемый результат |
| --- | --- |
| Нет карточки по синтетическому UUID | GET 404 с текстом о ненайденной заявке в `detail` |
| Некорректный UUID | GET 422, `detail` — массив ошибок |
| POST без содержательного поля | 422, `detail` — массив ошибок валидации |
| Повтор одного `external_id` | Сначала 201, затем 409 `{"detail":"external_id_conflict"}` |
| PATCH с ревизией до уточнения C | 409 `{"detail":"revision_conflict"}` |
| Повторный `/assign` без выполненного claim | 409 `{"detail":"request_not_ready"}`, заявка не меняется |
| Неготовая карточка | C до уточнения или E1 после разбора · 409 `request_not_ready` |

```sh
command -v uuidgen >/dev/null || exit 1
lat_missing_id=$(uuidgen | tr '[:upper:]' '[:lower:]') || exit 1
lat_http 404 "$lat_api/api/v1/requests/$lat_missing_id" |
  jq -e --arg id "$lat_missing_id" 'select(.detail==("Заявка с id="+$id+" не найдена"))' || exit 1
lat_http 422 "$lat_api/api/v1/requests/not-a-uuid" |
  jq -e 'select((.detail|type)=="array")' || exit 1
lat_http 422 -H 'Content-Type: application/json' -d '{"source_channel":"api"}' \
  "$lat_api/api/v1/requests" | jq -e 'select((.detail|type)=="array")' || exit 1

lat_external="ms183-demo-$(uuidgen)" || exit 1
lat_duplicate=$(printf '%s\n' "$lat_full" | jq -c --arg ext "$lat_external" '.external_id=$ext') || exit 1
lat_create "$lat_duplicate" | jq -e --arg ext "$lat_external" \
  'select(.external_id==$ext) | {id,external_id,status}' || exit 1
lat_http 409 -H 'Content-Type: application/json' -d "$lat_duplicate" "$lat_api/api/v1/requests" |
  jq -e 'select(.detail=="external_id_conflict")' || exit 1

lat_http 409 -X PATCH -H 'Content-Type: application/json' -d "$lat_patch" \
  "$lat_api/api/v1/requests/$lat_c_id" | jq -e 'select(.detail=="revision_conflict")' || exit 1
lat_http 409 -X POST "$lat_api/api/v1/requests/$lat_e1_id/assign" |
  jq -e 'select(.detail=="request_not_ready")' || exit 1
```

Статистика, повторный `external_id`, невалидный POST и `revision_conflict` — четыре сценария без отдельных HTTP-тестов в историческом наборе MS1.7.4c. На MS1.8.4a все четыре проверены через учебный HTTP и read-only SQL. На MS1.8.4b их добавили в `RequestParsePostgresTest`. [HTTP-ошибки](reception-api.md#ошибки-и-проверки) · [Тестовый класс](../../app/tests/test_request_parse.py)

- `test_stats_summary_matches_persisted_requests`
- `test_duplicate_external_id_returns_conflict_without_mutation`
- `test_invalid_create_returns_422_without_persistence`
- `test_stale_revision_patch_returns_conflict_without_mutation`

На MS1.8.4b целевой запуск дал **4 passed**, весь класс — **26 passed**, без отказов, ошибок и пропусков в обоих запусках на PostgreSQL 16.16. Без тестового URL четыре новых метода корректно пропустились. На MS1.8.4c эти методы прошли в составе полного PostgreSQL-набора. [Итоговая регрессия](#итоговая-регрессия-ms184c)

Технические сбои внешнего NLP показывайте по тестам с локальным `MockTransport` или сохранённой диагностике, поскольку Mock не воспроизводит транспортные ошибки провайдера.

### G. Безопасная граница назначения

В блоке используется UUID готовой карточки A. Для короткого показа подставьте `lat_c_id` в первую строку после успешного повторного разбора C.

```sh
lat_g_id="${lat_a_id:?Сначала получите UUID готовой карточки}"
lat_before=$(lat_get "$lat_g_id" | jq -ec 'select(.status=="parsed" and .assigned_contractor_id==null)
  | {status,revision,validated_revision,assigned_contractor_id}') || exit 1
for lat_repeat in 1 2; do
  lat_http 409 -X POST "$lat_api/api/v1/requests/$lat_g_id/assign" |
    jq -e 'select(.detail=="request_not_ready")' || exit 1
done
lat_get "$lat_g_id" | jq -e --argjson before "$lat_before" \
  '{status,revision,validated_revision,assigned_contractor_id} | select(.==$before)' || exit 1
```

`request_not_ready` здесь означает закрытый публичный путь назначения. Сохранённая readiness остаётся актуальной. Для уже переданных или назначенных карточек действует `dispatch_already_started`. Повторный публичный вызов сам по себе этот статус не создаёт.

Внутренний `await RequestDispatchService(...).claim_dispatch(request_id)` меняет состояние на `dispatching` и возвращает `DispatchSnapshot` после commit. Это внутренняя операция с записью и историей, без подбора или назначения. Автоматического восстановления после сбоя будущего получателя пока нет. Для показа используйте статический снимок или существующий тест вместо вызова на демонстрационной карточке. [Снимок и граница Module 2](module2-handoff.md#dispatchsnapshot)

### Статус проверки сценариев

На MS1.8.4a использовали отдельную архивную копию HEAD, Docker Engine 29.5.2, Compose 5.1.4, PostgreSQL 16.16, Redis 7.4.12 и явный `NLP_PROVIDER=mock`. Вместо новой сборки использован локальный ARM64-образ с проверенным Dockerfile, совпадающими `pixi.toml` и `pixi.lock` и 110 установленными пакетами из lock-файла. Свежая сборка и вариант Pixi на хосте практически не запускались.

Первая попытка с `internal: true` не опубликовала порт PostgreSQL на этом Engine. Повторный прогон использовал отдельный bridge с отключённым IP masquerade и всеми пятью портами на `127.0.0.1`. Полная блокировка исходящего трафика при этом отдельно не доказана. Загрузок образов и обращений к GigaChat или OAuth не выполняли.

| Сценарий | Наблюдение по HTTP | Подтверждение в PostgreSQL |
| --- | --- | --- |
| A | 201 при создании, 200 при разборе и чтении. `parsed`, публичный `parsed_data=null`. | Готовая ревизия 1, внутренняя обёртка без NLP, три события. |
| B | 201 и 200. Mock извлёк `towing`, Казань и `accident`. `parsed`, evidence в публичной проекции отсутствует. | Сохранён результат Mock с evidence. |
| C | 201, затем 200 с `needs_clarification`, 409 на `/assign`, 200 на PATCH и на повторный разбор. | Проверка ревизии 1 инвалидирована, ревизия 2 готова. Шесть последовательных событий. |
| D | 201 и 200. Итоговый Учебноград, Казань в NLP, `blocking_conflict` по городу. Дополнительный `/assign` вернул 409. | Структурированный источник сохранил приоритет. Отказ не изменил карточку или историю. |
| E1 и E2 | Обе заявки дали 201 и 200. E1 требует уточнения оборудования, E2 с `wheel_dollies` готова. | У E1 сохранён пропуск. У E2 сохранено требование к оборудованию. |
| Список, статистика и отмена | 200 для списка, счётчиков, GET и обоих DELETE. | Фильтры, размер страницы и счётчики совпали с SQL. Повторная отмена не добавила события. |
| F | 404 для отсутствующего UUID, 422 для неправильного UUID и невалидного POST, 409 для дубликата, старой ревизии и назначения E1. | Все отклонённые операции сохранили карточки, счётчики и историю. Для дубликата осталась одна запись и одно событие регистрации. |
| G | Два `409 request_not_ready` для готовой A, обе ревизии и статус сохранились. | Исполнитель не назначен. Готовность и история прежние, `dispatch_started` отсутствует. |

`/health`, OpenAPI, HTML Swagger и ReDoc и `/metrics` вернули 200. Prometheus показал target `app:8000/metrics` в состоянии `up`, Grafana подтвердила источник Prometheus со статусом `OK`. Браузерная отрисовка Swagger и ReDoc без внешних ресурсов не проверялась. После `stop → up` тот же кластер и Alembic head сохранились, снимки восьми карточек, 24 событий и статистики совпали. Это проверка перезапуска с теми же томами. Восстановление из резервной копии в этот прогон не входило. Всего выполнено 37 сценарных HTTP-запросов по всем восьми REST-операциям: 19 ответов `200`, 8 ответов `201`, 7 ответов `409`, 2 ответа `422` и 1 ответ `404`.

## Автоматизированные тесты

### Офлайн без PostgreSQL

Из `app/` с уже установленным окружением Pixi. В стандартном запуске `env -i` убирает унаследованные переменные, включая тестовый URL и ключ. Само по себе это не отключает dotenv в Pydantic. Тестовые модули создают `NLPSettings(_env_file=None)` или подменяют `env_file` до импорта приложения. Для явного отключения на весь прогон можно использовать тот же приём, который применяется перед Alembic в протоколе MS1.7.4c.

```sh
env -i PATH=/usr/bin:/bin NLP_PROVIDER=mock .pixi/envs/default/bin/python -B - <<'PY'
import unittest

from nlp_config import NLPSettings

NLPSettings.model_config["env_file"] = None
unittest.main(module=None, argv=["unittest", "discover", "-s", "tests", "-v"])
PY
```

Обычная команда из протокола — `env -i PATH=/usr/bin:/bin .pixi/envs/default/bin/python -B -m unittest discover -s tests -v`. Без `LAT_PROCESSING_TEST_DATABASE_URL` сценарии processing, parse и dispatch, требующие PostgreSQL, пропускаются. Транспорт GigaChat проверяется локальными заглушками без внешнего ключа. Сохранённый результат после MS1.7.4b.3 — **203 passed, 0 failed, 58 skipped**. [Протокол офлайн-проверок](evaluation.md#ms174b3-импорт-и-семантическая-агрегация) · [Импорт настроек в тестах](../../app/tests/test_request_processing.py)

### Полная PostgreSQL-регрессия

Следуйте протоколу MS1.7.4c. Используйте отдельный одноразовый контейнер PostgreSQL, локальный образ с `--pull=never`, временное хранилище `tmpfs`, отдельную сеть, динамический порт на `127.0.0.1` и тестовые роль и БД `lat_processing_test`. Сверьте системный идентификатор кластера, роль, БД и версию через опубликованный порт и из контейнера. Перед миграциями проверьте, что тестовая схема пуста.

Задайте `DATABASE_URL` для Alembic и `LAT_PROCESSING_TEST_DATABASE_URL` для unittest на эту же подтверждённую тестовую БД. Протокол задаёт `NLP_PROVIDER=mock`, отключает dotenv для Alembic и проверяет `upgrade head`, `current --check-heads`, `alembic check`. Интеграционные тесты используют ASGI-транспорт без запуска сетевого приложения и могут очищать тестовые таблицы. Используемый демонстрационный стенд, общая БД и БД заказчика для этого не подходят. После проверки очищаются только ресурсы, созданные для теста.

Сохранённый результат MS1.7.4c — **261 passed, 0 failed, 0 skipped**, PostgreSQL **16.16**, Alembic **`0002_module1_models (head)`**. [Исторический протокол и команды](evaluation.md#ms174c-интеграционная-регрессия-postgresql)

### Итоговая регрессия MS1.8.4c

28 ноября 2026 года оба полных запуска использовали штатный `unittest` из приватной копии `git archive HEAD` с актуальным тестовым файлом MS1.8.4b. Использовались Python 3.12.16 из существующего Pixi-окружения, очищенное окружение, отключённый dotenv и `NLP_PROVIDER=mock`. Контроль соединений в Python-процессе запрещал подключения в офлайн-режиме и допускал только подтверждённый loopback-порт во втором. Реальных внешних вызовов GigaChat и OAuth не было.

| Режим | Обнаружено | Прошли | Отказы | Ошибки | Пропущены |
| --- | ---: | ---: | ---: | ---: | ---: |
| Офлайн | 265 | 203 | 0 | 0 | 62 |
| Одноразовая PostgreSQL 16.16 | 265 | 265 | 0 | 0 | 0 |

Офлайн пропущены 18 тестов обработки, 26 REST-разбора и 18 диспетчеризации из-за отсутствия `LAT_PROCESSING_TEST_DATABASE_URL`. Во втором режиме прошли все 62 метода, включая [четыре HTTP-теста MS1.8.4b](#f-ошибки-и-защита-rest). До и после тестов `alembic current --check-heads` показал `0002_module1_models (head)`, а `alembic check` — `No new upgrade operations detected`. Снимки схемы совпали. Свежая сборка приложения и первый запуск FastAPI через Pixi на чистом хосте остаются за рамками этой регрессии.

### Локальная оценка качества по желанию

Корпус из 100 синтетических обращений, локальные Mock baseline, Oracle и Privacy, сравнительные и семантические агрегаты доступны в материалах MS1.7. Команды из раздела «Команды» оценочного документа запускаются из `app/` с явными локальными режимами. Для новых отчётов задайте ещё не существующие выходные каталоги внутри отдельного каталога из `mktemp -d`. Архивные результаты сохраняйте. [Описание корпуса](../../mock_data/evaluation/README.md) · [Локальные команды](evaluation.md#команды) · [Архив результатов](evaluation-results/) · [Сравнительный отчёт](evaluation-summary.md) · [Семантические агрегаты](evaluation-results/semantic-summary.json)

Архивный внешний Development охватил 23 из 23 допущенных случаев. Внешний Evaluation остановлен после повторного `sensitive_response` на 16 из 58 запланированных случаев. Синтетические входы и неполный охват ограничивают выводы. Возобновление внешнего Evaluation не требуется ни для демонстрации, ни для MS1.8.4.

## Диагностика

| Симптом | Первая проверка | Избегайте |
| --- | --- | --- |
| Docker Engine недоступен | Сверьте локальный контекст через `docker context show` и проверьте Engine через `docker info --format '{{.ServerVersion}} {{.Architecture}}'`. [Инфраструктура](infrastructure.md) | Подключения к случайному удалённому контексту. |
| Порт занят | Проверьте выбранные порты учебного проекта и адрес клиента. [Порты](infrastructure.md#окружение-и-безопасность) | Остановки чужих контейнеров или публикации учебного порта наружу. |
| Pixi не поддерживает платформу или отсутствуют зависимости | Сверьте архитектуру и платформы в `pixi.toml`. Для подготовки окружения используйте каталог `app/` и `pixi install --locked`. [Платформы](infrastructure.md#требования-и-apple-silicon) | Самовольного изменения lock-файла и установки поверх чужого окружения. |
| `/health` · 503, `database=false` | Проверьте состояние учебной PostgreSQL, адрес из контекста приложения и ревизию целевой БД. [Доступность](infrastructure.md#готовность-диагностика-и-сохранность) | Публикации `DATABASE_URL` и запуска миграций на неизвестной БД. |
| `/health` · 503, `redis=false` | Проверьте учебный Redis, `PING` и соответствие адреса хосту или сети Compose. [Доступность](infrastructure.md#готовность-диагностика-и-сохранность) | Сброса данных чужого Redis. |
| Ошибка миграции, другая ревизия или подозрение на неверную БД | Остановите запуск. Сверьте проект, БД, роль, том и `alembic current --check-heads`. Для старой схемы сравните DDL. [Миграции](database-migrations.md) · [Старая схема](infrastructure.md#существующая-база-без-истории-alembic) | Произвольного `stamp`, downgrade или удаления тома. |
| 422 на REST | Проверьте UUID, обязательные входные поля, типы и массив диагностик `detail`. [REST](reception-api.md#ошибки-и-проверки) | Добавления служебных полей для обхода схемы. |
| 409 `revision_conflict` | Получите текущую карточку, сравните изменение и соберите PATCH заново. [Ревизии](architecture.md#ревизии-и-конкурентная-обработка) | Автоматического повтора со старой ревизией. |
| `request_not_ready` или `dispatch_already_started` | Проверьте статус, ревизию и актуальные `blocking_reasons` через GET. Для готовой заявки публичный 409 ожидаем. [Граница](module2-handoff.md#публичный-rest) | Прямой установки статуса, вызова claim для просмотра формата или повтора подбора. |
| Выбран другой NLP-провайдер | Проверьте явно заданный `NLP_PROVIDER` и источник настроек. Перезапустите только учебное приложение при смене настройки. [Mock](#mock-для-демонстрации) | Неявного fallback или демонстрации, зависящей от внешнего вызова. |
| Конфигурация GigaChat, TLS, тайм-аут или evidence | Используйте фиксированный код ошибки и локальную сводку из отдельного smoke или транспортного теста. [Диагностика NLP](#безопасный-ввод-и-smoke) | Вывода ключа, отключения TLS или проверки чувствительных данных, случайных внешних повторов. |

## Остановка стенда

Для локального Uvicorn завершите процесс через Ctrl+C в его терминале. Для отдельного Compose из корня той же учебной копии используйте сохранённую функцию и тот же env-файл.

```sh
lat_compose ps
lat_compose stop
lat_compose ps
```

Для штатного проекта с подтверждённым именем и настройками действует `docker compose stop` с теми же параметрами проекта, с которыми он запускался. Остановка сохраняет данные в томах. При следующем запуске сверяйте имя, env-файл и порты. Для удаления одноразовых ресурсов сначала отдельно подтвердите принадлежность контейнеров, сети и томов этому проекту и отсутствие нужных данных. Основной путь завершения сохраняет ресурсы для последующей проверки сохранности.

## План презентации

Время — план показа, репетиция на MS1.8.3 не проводилась.

### Основной показ на 5–7 минут

1. **Около 1 минуты.** Объяснить роль модуля 1 и профиль городской эвакуации. Показать `/health` и Swagger запущенного учебного стенда в режиме Mock.
2. **Около 2 минут.** По C зарегистрировать карточку без адреса назначения, запустить `/parse` и показать `needs_clarification`, `destination_location`, блокер и отказ назначения.
3. **Около 2 минут.** Считать ревизию, уточнить адрес, показать `new` с новой ревизией и затем `parsed` с актуальным решением. Выполнить G с `lat_c_id` и показать отказ `/assign` и отсутствие назначения.
4. **Около 1 минуты.** Показать статический `DispatchSnapshot`, границу модуля 2 и итог полной PostgreSQL-регрессии MS1.8.4c. Отметить неполный внешний Evaluation и синтетический характер данных.

### Расширенный технический показ на 10–15 минут

1. Начать с архитектурной схемы и проверки стенда. Выполнить A и B, чтобы сравнить структурированный путь без адаптера и реальное локальное извлечение Mock.
2. Использовать C и D, чтобы показать актуализацию ревизии, блокер отсутствия данных и приоритет структурированного города при конфликте с NLP.
3. На E1 и E2 показать, как оборудование меняет результат готовности при заблокированных колёсах. Из F выбрать проверку устаревшей ревизии, при наличии времени показать статистику или логическую отмену.
4. Выполнить G и предъявить статический `DispatchSnapshot`. Объяснить, что статус `dispatching` возможен через внутреннюю транзакцию, а назначение исполнителя относится к будущей интеграции.
5. Показать архивное сравнение Mock и GigaChat из MS1.7 и итоговую регрессию PostgreSQL из MS1.8.4c. Один отдельный smoke возможен только после согласования доступа, TLS и бюджета.

## Границы MVP и подробные материалы

Профиль проверяет готовность карточки городской эвакуации. Другие услуги могут регистрироваться, для них текущий профиль допуска не действует. Карточка не подтверждает доступность экипажа, пригодность его техники, назначение, ETA или SLA. Ограничения и состав будущего интерфейса обсуждаются отдельно.

- Структура модуля и переходы. [Архитектура](architecture.md)
- Первый запуск, существующие базы и актуальная схема. [Инфраструктура](infrastructure.md) · [Миграции](database-migrations.md)
- Входы, проекции и ошибки API. [REST API](reception-api.md) · [Учебные данные](../../mock_data/README.md)
- Настройки провайдеров, нормализация и readiness. [NLP-адаптеры](nlp-adapters.md) · [Правила обработки](normalization-validation.md)
- Внутренний снимок и вопросы к получателю. [Проект передачи](module2-handoff.md)
- Тесты, эксперименты и границы выводов. [Методика](evaluation.md) · [Сравнительный отчёт](evaluation-summary.md)
