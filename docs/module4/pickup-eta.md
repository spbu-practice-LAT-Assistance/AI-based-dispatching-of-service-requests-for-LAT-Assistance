# Как получить время доезда эвакуатора

Модуль 4 уже возвращает время доезда в поле `RoutePlan.approach.duration_seconds`. Это число секунд от текущей позиции эвакуатора до места погрузки. Для оценки скорости прибытия к клиенту передавайте модулю 3 значение этого поля.

| Поле | Единицы | Значение |
| --- | --- | --- |
| `approach.duration_seconds` | Секунды | Расчётное время доезда эвакуатора до клиента |
| `approach.distance_meters` | Метры | Холостой пробег до клиента |
| `tow.duration_seconds` | Секунды | Расчётное время движения от места погрузки до места разгрузки |

Время подтверждения заявки и время погрузки не входят в `approach.duration_seconds`. Параметр `loading_duration_seconds` сдвигает расчётное время отправления второго плеча. В `RoutePlan` приходят оценки обоих плеч, профили техники и тип данных о пробках. Геометрия пути в этот контракт не входит. [Схема RoutePlan](../../app/schemas/routing.py)

## Вызов из модуля 2

1. Получить `DispatchSnapshot` через `RequestDispatchService.claim_dispatch(request_id)`. Для расчёта нужны координаты погрузки `location_lat` и `location_lon`, а также координаты разгрузки `destination_lat` и `destination_lon`.
2. Для кандидата, прошедшего обязательный отбор, подготовить `TowTruck`. В `position` передать текущие координаты машины. В `empty_profile` и `loaded_profile` передать фактическую массу в тоннах (`weight_t`) и габариты в метрах (`height_m`, `width_m`, `length_m`) до и после погрузки.
3. Вызвать `plan_for_dispatch` и извлечь время из результата со статусом `ok`. Модулю рейтинга достаточно передать идентификатор кандидата и число секунд.

```python
from config import settings
from schemas.routing import RoutePlan, RouteStatus, TowTruck
from services.request_dispatch import DispatchSnapshot
from services.routing import create_routing_service


def get_eta_to_pickup_seconds(plan: RoutePlan) -> float | None:
    if plan.status != RouteStatus.OK or plan.approach is None:
        return None
    return plan.approach.duration_seconds


async def calculate_candidate_route(
    snapshot: DispatchSnapshot,
    truck: TowTruck,
    *,
    loading_duration_seconds: int = 0,
) -> RoutePlan:
    async with create_routing_service(
        settings.ROUTING_PROVIDER,
        settings.YANDEX_ROUTER_API_KEY,
        timeout_seconds=settings.YANDEX_ROUTER_TIMEOUT_SECONDS,
    ) as routing:
        return await routing.plan_for_dispatch(
            snapshot, truck, loading_duration_seconds=loading_duration_seconds,
        )


# Внутри асинхронного сценария подбора:
# plan = await calculate_candidate_route(snapshot, truck)
# eta_seconds = get_eta_to_pickup_seconds(plan)
```

`get_eta_to_pickup_seconds` — пример функции на стороне потребителя. Она читает готовый `RoutePlan` без повторного запроса к Яндексу. Если результат равен `None`, обработайте `plan.status`. Кандидат с частично рассчитанной подачей и неудачным плечом перевозки не допускается к автоматическому подбору. [Обработка статусов](routing.md#контракт-с-модулем-2)

## Проверка через демо API

На запущенном стенде с `ROUTING_DEMO_ENABLED=true` выполните из корня репозитория:

```sh
curl -fsS http://localhost:8000/api/v1/routing/plan \
  -H 'Content-Type: application/json' \
  --data-binary @mock_data/sample_routing_request.json \
  | jq -e 'select(.status == "ok") | .approach.duration_seconds | numbers'
```

При успешном расчёте команда выведет одно число в секундах. В отдельном живом прогоне по заявке с Ford Transit оно составило `2621.42`, то есть **43 мин 41 с**. Файл `sample_routing_request.json` содержит другой учебный сценарий, поэтому его результат будет отличаться. [Настройка стенда и провайдера](routing.md#демонстрация-через-api)
