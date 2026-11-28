# Как получить время доезда эвакуатора

Модуль 4 возвращает время доезда в поле `RoutePlan.approach.duration_seconds`. Это число секунд от текущей позиции эвакуатора до места погрузки. МС3 получает это значение из результата вызова МС4 после того, как МС2 передал ему отобранных кандидатов.

| Поле | Единицы | Значение |
| --- | --- | --- |
| `approach.duration_seconds` | Секунды | Расчётное время доезда эвакуатора до клиента |
| `approach.distance_meters` | Метры | Холостой пробег до клиента |
| `tow.duration_seconds` | Секунды | Расчётное время движения от места погрузки до места разгрузки |

Время подтверждения заявки и время погрузки не входят в `approach.duration_seconds`. Параметр `loading_duration_seconds` сдвигает расчётное время отправления второго плеча. В `RoutePlan` приходят оценки обоих плеч, профили техники и тип данных о пробках. Геометрия пути в этот контракт не входит. [Схема RoutePlan](../../app/schemas/routing.py)

## Вызов из модуля 3

Для списка используйте `plan_for_candidates(snapshot, candidates)`. МС2 передаёт МС3 снимок заявки и отобранные машины. В успешном результате по каждой машине доступны `eta_to_pickup_seconds` и `plan.tow.duration_seconds`. [Пакетный контракт](batch-contract.md)

Ниже пример для одной машины. `DispatchSnapshot` приходит от МС2, который получил его через `RequestDispatchService.claim_dispatch(request_id)`. `TowTruck` содержит текущую позицию, фактическую массу в тоннах и габариты в метрах до и после погрузки. МС3 вызывает `plan_for_dispatch` и извлекает время из результата со статусом `ok`.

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


# Внутри асинхронного сценария оценки:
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
