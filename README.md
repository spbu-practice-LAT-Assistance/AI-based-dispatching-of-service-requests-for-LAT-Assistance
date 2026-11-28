# AI-based-dispatching-of-service-requests-for-LAT-Assistance

Командный проект учебной практики СПбГУ **«ИИ-диспетчеризация сервисных заявок “ЛАТ Ассистанс”»**. Система предназначена для обработки обращений за автопомощью от регистрации и уточнения до подбора исполнителя и контроля исполнения.

NLP извлекает из текста факты об услуге, причине обращения, автомобиле и условиях исполнения. Прикладная логика приводит значения к общему формату, объединяет их с данными карточки и проверяет полноту и непротиворечивость текущей ревизии. Подбор исполнителя требует данных о доступности и возможностях кандидатов и относится к следующему модулю.

## Архитектура и стек технологий

Проект развивается как модульный монолит на FastAPI. REST API валидирует входные данные через Pydantic, прикладные сервисы обрабатывают заявку, PostgreSQL хранит карточку и историю переходов. [Архитектура модуля 1](docs/module1/architecture.md)

| Компонент | Технологии и текущая роль |
| --- | --- |
| API и прикладная логика | Python 3.12, FastAPI, Pydantic v2, Uvicorn |
| Хранение и миграции | PostgreSQL (`postgres:16-alpine` в Compose), SQLAlchemy 2, asyncpg и Alembic |
| Извлечение фактов | Детерминированный локальный Mock по умолчанию, опциональный GigaChat через HTTPX |
| Redis | `redis:7-alpine` в Compose. Клиент управляется приложением, `PING` входит в `/health`. В обработке заявки отсутствуют Redis-очередь и геокэш. |
| Мониторинг | FastAPI публикует HTTP-метрики на `/metrics`. Prometheus опрашивает приложение, Grafana получает источник Prometheus через provisioning. Конфигурация репозитория охватывает технические метрики HTTP, бизнес-метрики SLA и готовые SLA-дашборды в неё не входят. |
| Среда | Pixi фиксирует зависимости в `app/pixi.lock`. Docker Compose поднимает приложение, хранилище и наблюдаемость. Dockerfile фиксирует образ Pixi по digest, Compose фиксирует образы Prometheus и Grafana. |

| Направление проекта | Состояние в этой ветке |
| --- | --- |
| 1. Приём и классификация, основная инфраструктура | Реализованы REST-приём и уточнение, хранение и история, отдельный разбор с Mock или GigaChat, нормализация, слияние, проверка готовности и внутренний допуск. Есть тесты и сохранённая оценка качества. Профиль готовности MVP — городская эвакуация (`towing`). Другие услуги можно зарегистрировать по общему входному контракту. |
| 2. Подбор и назначение исполнителей | Получатель модуля 2 пока не подключён. Внутренний `RequestDispatchService.claim_dispatch` выдаёт снимок и переводит заявку в `dispatching`. Исполнитель при этом не назначается. Публичный `/assign` блокирует назначение. |
| 4. Маршрутизация | Расчёт подачи и перевозки для одной техники с разными профилями. Внутренний контракт для подбора и отдельный демонстрационный API. [Контракт и запуск](docs/module4/routing.md) |
| 3. Рейтинг исполнителей, 5. Контроль SLA и эскалации | Направления общей архитектуры. |

[Текстовая схема](architecture.txt), [архитектурный эскиз](Lat_Assistance_System_Architecture_Preview.pdf) и [сравнение технологических вариантов](Сравнение_технологического_стека_проекта.pdf) фиксируют ранние проектные решения.

## Быстрый запуск

Для Compose нужны Docker Engine и Docker Compose с поддержкой `up --wait`. Для локального запуска приложения нужен Pixi. Поддерживаемые манифестом платформы и настройки портов описаны в [инфраструктурной инструкции](docs/module1/infrastructure.md). Начните с `NLP_PROVIDER=mock`, указанного в шаблоне настроек. Этот режим работает без ключа GigaChat.

### Полный стенд через Docker Compose

Из корня репозитория подготовьте локальные настройки. Если файл уже есть, проверьте в нём режим Mock и адрес тестового хранилища.

```sh
test -f .env || cp .env.example .env
docker compose config --quiet
```

Следующая последовательность подходит для пустой БД или БД с известной историей Alembic. Для БД, созданной через `create_all`, сначала выполните [сверку с базовой ревизией](docs/module1/infrastructure.md#существующая-база-без-истории-alembic).

```sh
docker compose build app
docker compose up -d --wait postgres redis
docker compose run --rm --no-deps app pixi run --locked alembic upgrade head
docker compose run --rm --no-deps app pixi run --locked alembic current --check-heads
docker compose up -d --wait
```

Порты по умолчанию дают [Swagger UI](http://localhost:8000/docs), [ReDoc](http://localhost:8000/redoc), [проверку зависимостей](http://localhost:8000/health), [Prometheus](http://localhost:9090) и [Grafana](http://localhost:3000).

### Локальный запуск FastAPI через Pixi

Подготовьте PostgreSQL и Redis. Если они запущены в Compose, задайте для процесса на хосте `DATABASE_URL` и `REDIS_URL` с адресом `127.0.0.1` и опубликованными портами. Миграции применяются к БД из `DATABASE_URL`. [Настройки локального окружения](docs/module1/infrastructure.md#окружение-и-безопасность)

```sh
cd app
pixi install --locked
export NLP_PROVIDER=mock
pixi run --locked alembic upgrade head
pixi run --locked dev
```

Для запуска без автоперезагрузки используется задача `start`.

## Структура проекта

```text
.
├── app/
│   ├── main.py, config.py, nlp_config.py   # FastAPI и настройки
│   ├── routers/                          # REST API заявок
│   ├── schemas/                          # Pydantic-схемы API и внутренней обработки
│   ├── services/                         # Приём, обработка, NLP и допуск
│   ├── models/                           # ORM-модели заявки, заказчика и истории
│   ├── migrations/                       # Alembic, ревизии схемы
│   ├── evaluation/                       # Инструменты измерения качества
│   ├── tests/                            # Модульные и интеграционные тесты
│   └── pixi.toml, pixi.lock, Dockerfile    # Среда выполнения и образ приложения
├── docs/module1/                         # Документация и архив оценки качества
├── mock_data/                            # Примеры заявок и синтетический корпус
├── monitoring/                           # Конфигурация Prometheus и Grafana
├── docker-compose.yml                    # Стенд из пяти сервисов
└── .env.example                          # Шаблон локальных настроек
```

## Тестирование API

В Swagger или через `curl` зарегистрируйте учебную карточку без текста, затем отдельно запустите `/parse`. Для примера в терминале нужен `jq`. Структурированный путь проходит проверку готовности без вызова NLP.

```sh
lat_request_id=$(curl -fsS http://localhost:8000/api/v1/requests \
  -H 'Content-Type: application/json' \
  -d '{
    "source_channel": "api",
    "service_type": "towing",
    "city": "Учебноград",
    "location_address": "Учебный проезд, 7",
    "destination_address": "Учебный бокс Маяк",
    "vehicle_category": "passenger_car",
    "execution_conditions": {"wheels_locked": false, "access_restricted": false},
    "equipment_requirements": []
  }' | jq -er '.id')

curl -fsS -X POST "http://localhost:8000/api/v1/requests/$lat_request_id/parse"
curl -i -X POST "http://localhost:8000/api/v1/requests/$lat_request_id/assign"
curl -fsS http://localhost:8000/api/v1/requests/stats/summary
```

Для этой карточки ожидаются `parsed` после разбора и `409 request_not_ready` на публичном `/assign` с сохранением статуса. [Контракт REST API](docs/module1/reception-api.md) · [Учебные данные](mock_data/README.md)

### Автоматические тесты и результаты

Запускайте короткий офлайн-пример из каталога `app/` проверенной учебной копии без корневого `.env` и `app/.env`. Относительный путь подходит, если совместимый Pixi Python уже доступен в `.pixi/envs/default/bin/`. В архивной копии можно указать абсолютный путь к существующему совместимому Pixi Python.

```sh
env -i PATH=/usr/bin:/bin NLP_PROVIDER=mock \
  .pixi/envs/default/bin/python -B -m unittest discover -s tests -v
```

`env -i` очищает унаследованное окружение. Pydantic по-прежнему может загрузить dotenv. На MS1.8.4c запускали тесты из приватной архивной копии, отключали dotenv до импорта приложения и ограничивали сетевые соединения через Python audit hook. [Безопасный офлайн-запуск](docs/module1/demo-guide.md#офлайн-без-postgresql)

Для интеграционных сценариев нужна отдельная PostgreSQL и переменная `LAT_PROCESSING_TEST_DATABASE_URL`. Без неё эти сценарии пропускаются. На MS1.8.4c 28 ноября 2026 года офлайн обнаружены **265 тестов**, из них **203 прошли и 62 штатно пропущены**. На отдельной PostgreSQL **16.16** прошли **все 265 тестов**. В обоих прогонах было 0 отказов и 0 ошибок. Alembic до и после PostgreSQL-прогона подтвердил `0002_module1_models (head)` и отсутствие новых операций миграции. Исторические результаты MS1.7 — 203 прошедших и 58 пропущенных офлайн, 261 прошедший без пропусков на PostgreSQL 16.16. [Итоговая регрессия и четыре новых HTTP-теста](docs/module1/demo-guide.md#итоговая-регрессия-ms184c) · [Исторический протокол](docs/module1/evaluation.md#ms174c-интеграционная-регрессия-postgresql)

В профиле MVP городской эвакуации на учебном Compose-стенде проверены все восемь REST-операций и сценарии A–G за 37 HTTP-запросов. После `stop → up` сохранились восемь карточек и 24 события истории. Mock работает по умолчанию, GigaChat подключается опционально. Публичный `/assign` блокирует назначение. Получатель модуля 2 пока не подключён, проект контракта подготовлен для согласования. [Практическая проверка и ограничения](docs/module1/demo-guide.md#статус-проверки-сценариев) · [Архитектура](docs/module1/architecture.md#тестируемость-оценка-и-ограничения) · [Проект контракта](docs/module1/module2-handoff.md)

В эксперименте с GigaChat-2-Max завершены 23 из 23 допущенных случаев Development и 16 из 58 запланированных случаев Evaluation. Evaluation остановлена после второго `sensitive_response`. Синтетический корпус и неполная внешняя выборка ограничивают выводы о качестве и применимости к реальным заявкам. [Сравнительный отчёт](docs/module1/evaluation-summary.md)

## Документация модуля 1

| Материал | Что в нём искать |
| --- | --- |
| [Архитектура](docs/module1/architecture.md) | Границы, слои, схемы обработки и хранения, внутренний допуск |
| [Запуск и демонстрация](docs/module1/demo-guide.md) | Учебный стенд, Mock и GigaChat, REST-сценарии и тесты |
| [Передача в модуль 2](docs/module1/module2-handoff.md) | Python-интерфейс, поля снимка, примеры и вопросы для согласования |
| [Контракт данных MS1.1](docs/module1/data-contract.md) | Исторические решения и предложения для согласования |
| [REST API](docs/module1/reception-api.md) | Методы, примеры запросов, статусы и ошибки |
| [NLP-адаптеры](docs/module1/nlp-adapters.md) | `NLPResult`, Mock, GigaChat, evidence и транспорт |
| [Нормализация и готовность](docs/module1/normalization-validation.md) | Правила полей, происхождение, блокирующие условия и транзакции |
| [Тестирование и оценка качества](docs/module1/evaluation.md) | Методика, воспроизведение и результаты регрессии |
| [Сравнительный отчёт](docs/module1/evaluation-summary.md) | Сравнение провайдеров, семантическое ревью и ограничения |
| [Инфраструктура](docs/module1/infrastructure.md) · [Миграции](docs/module1/database-migrations.md) | Compose, Pixi, PostgreSQL, Redis, наблюдаемость и обновление схемы |
