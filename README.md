# AI-based-dispatching-of-service-requests-for-LAT-Assistance

Репозиторий для проектной учебной практики СПбГУ на тему **"ИИ-диспетчеризация сервисных заявок «ЛАТ Ассистанс»"**.

---

## 🏗 Архитектура и стек технологий

Демонстрационный MVP развивается как модульный монолит на FastAPI с общей PostgreSQL.

| Компонент | Технология | Назначение |
|---|---|---|
| **API Gateway & Backend** | **FastAPI + Pydantic v2** | REST API, валидация схем, асинхронный пайплайн |
| **База данных** | **PostgreSQL 16 + AsyncPG** | Хранение заявок, подрядчиков, JSONB-полей NLP |
| **Кэш и очереди** | **Redis 7** | Брокер фоновых задач, оперативный кэш геопозиций |
| **NLP / Извлечение сущностей** | **GigaChat API (JSON Schema)** *(mock в dev)* | Парсинг свободной речи, извлечение марки, проблемы, скрытых деталей |
| **Ранжирование подрядчиков** | **CatBoost / scikit-learn** *(проект модуля 2)* | Планируемый подбор исполнителя с учётом SLA |
| **Маршрутизация и VRP** | **Google OR-Tools + OSRM** | Построение матриц расстояний и решение задач объединения плеч |
| **Мониторинг** | **Prometheus + Grafana** | Метрики задержек, отслеживание дедлайнов SLA, дашборды |
| **Пакетный менеджер** | **Pixi** | Управление зависимостями и средой выполнения внутри Docker и локально |

---

## 🚀 Быстрый запуск

### Предварительные требования
- Docker и Docker Compose (v2)

### 1. Клонирование и настройка переменных
```bash
test -f .env || cp .env.example .env
```

### 2. Запуск с чистой или уже версионированной БД

Если БД создавалась через `create_all`, сначала сверьте её схему с базовой ревизией по [инструкции перехода на Alembic](docs/module1/infrastructure.md#существующая-база-без-истории-alembic).

```bash
docker compose config --quiet
docker compose build app
docker compose up -d --wait postgres redis
docker compose run --rm --no-deps app pixi run --locked alembic upgrade head
docker compose up -d --wait
```

Сервисы будут доступны по следующим адресам:
- **FastAPI Документация (Swagger UI):** [http://localhost:8000/docs](http://localhost:8000/docs)
- **FastAPI Альтернативная документация (ReDoc):** [http://localhost:8000/redoc](http://localhost:8000/redoc)
- **Проверка здоровья (Healthcheck):** [http://localhost:8000/health](http://localhost:8000/health)
- **Prometheus UI:** [http://localhost:9090](http://localhost:9090)
- **Grafana UI:** [http://localhost:3000](http://localhost:3000) *(логин: `admin`, пароль: `admin`)*

---

## 📦 Структура проекта

```text
.
├── app/                                 # Исходный код FastAPI сервиса
│   ├── models/                          # SQLAlchemy ORM модели
│   │   └── request.py                   # Модель сервисной заявки (ServiceRequest)
│   ├── schemas/                         # Pydantic v2 схемы валидации
│   │   └── request.py                   # Create, Update, Response, List схемы
│   ├── routers/                         # API эндпоинты
│   │   └── requests.py                  # CRUD заявок, /parse, /assign, /stats/summary
│   ├── services/                        # Сервисный слой и mock-модели
│   │   ├── mock_nlp.py                  # Имитация NLP (GigaChat) парсинга текста
│   │   └── mock_dispatch.py             # Историческая имитация подбора, вне REST API
│   ├── config.py                        # Настройки приложения из .env
│   ├── database.py                      # Подключение к PostgreSQL (async engine)
│   ├── redis_client.py                  # Клиент Redis
│   ├── main.py                          # Точка входа FastAPI приложения
│   ├── pixi.toml                        # Окружение и зависимости Pixi
│   ├── pixi.lock                        # Lock-файл зависимостей Pixi
│   └── Dockerfile                       # Контейнер приложения (на базе Pixi)
├── mock_data/                           # Наборы тестовых данных для симуляции
│   ├── sample_requests.json             # 10 разнородных заявок (звонки, чаты, API)
│   ├── sample_parsed_request.json       # Пример заявки после работы NLP
│   ├── sample_assigned_request.json     # Пример заявки с назначенным подрядчиком
│   ├── sample_contractors.json          # База из 8 подрядчиков автопомощи
│   ├── sample_request_lifecycle.json    # Жизненный цикл заявки (7 статусов)
│   └── README.md                        # Инструкция по тестированию мок-данных
├── monitoring/                          # Конфигурация наблюдаемости
│   ├── prometheus.yml                   # Таргеты сбора метрик
│   └── grafana/provisioning/            # Автоматическая настройка источников данных
├── docker-compose.yml                   # Оркестрация Postgres, Redis, App, Prometheus, Grafana
├── architecture.txt                     # Текстовое описание системной архитектуры
└── .env.example                         # Пример конфигурационного файла
```

---

## 🧪 Тестирование API

Для отправки тестовых запросов можно использовать Swagger по адресу `http://localhost:8000/docs` или `curl`:

```bash
# 1. Создание синтетической заявки
lat_request_id=$(curl -fsS -X POST http://localhost:8000/api/v1/requests \
  -H "Content-Type: application/json" \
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

# 2. Разбор и проверка готовности текущей ревизии (по умолчанию Mock)
curl -X POST "http://localhost:8000/api/v1/requests/$lat_request_id/parse"

# 3. Проверка публичной блокировки назначения (ожидается HTTP 409)
curl -i -X POST "http://localhost:8000/api/v1/requests/$lat_request_id/assign"

# 4. Сводная статистика для дашбордов
curl http://localhost:8000/api/v1/requests/stats/summary
```

Модуль 1 проверяет готовность заявки к диспетчеризации. Пока принимающий компонент модуля 2 отсутствует, `/assign` для готовой заявки возвращает `409 request_not_ready` и сохраняет её статус. [Правила допуска и интерфейс передачи](docs/module1/reception-api.md#допуск-к-диспетчеризации)
