# Модуль 4. Маршрутизация городской эвакуации

Модуль рассчитывает маршрут от текущей точки эвакуатора до места погрузки (`approach`) и маршрут от места погрузки до места назначения (`tow`). Для каждого плеча возвращаются метры, секунды, профиль техники и тип данных о пробках, если он известен.

## Вход и расчёт

- Координаты подачи, погрузки и разгрузки передаются как пары `latitude` и `longitude` в WGS84. Адреса должны быть преобразованы в подтверждённые координаты до вызова.
- `truck.empty_profile` и `truck.loaded_profile` содержат фактическую массу (`weight_t`) в тоннах и габариты в метрах. Дополнительно можно передать разрешённую максимальную массу (`max_weight_t`) и фактическую нагрузку на ось (`axle_weight_t`). Профиль с грузом включает габариты и массу всей загруженной техники.
- Адаптер Yandex Router API выполняет отдельный запрос с `mode=truck` для каждого плеча. Выезд на перевозку рассчитывается по времени подачи и `loading_duration_seconds` (по умолчанию 0). Расстояние и время складываются из шагов ответа провайдера. [Формат запроса](https://yandex.ru/maps-api/docs/router-api/request.html) · [Формат ответа](https://yandex.ru/maps-api/docs/router-api/response.html)
- Один расчёт для одного кандидата выполняет до двух запросов к Yandex без автоматических повторов. Локальный `mock` использует расстояние по прямой и фиксированную скорость для воспроизводимых примеров. Он не проверяет ограничения дорог.

## Контракт с модулем 2

После фильтра по доступности и технической совместимости МС2 передаёт МС3 снимок заявки и отобранные машины. МС3 получает время подачи и перевозки через МС4 и возвращает МС2 оценки. Для одной машины в МС4 доступен `routing.plan_for_dispatch(snapshot, truck)`. `snapshot` приходит из `RequestDispatchService.claim_dispatch`, а `truck` содержит текущую точку и оба профиля от источника данных исполнителя.

[Как получить время доезда для модуля рейтинга](pickup-eta.md)

```python
from services.routing import create_routing_service

async with create_routing_service(
    settings.ROUTING_PROVIDER,
    settings.YANDEX_ROUTER_API_KEY,
    timeout_seconds=settings.YANDEX_ROUTER_TIMEOUT_SECONDS,
) as routing:
    plan = await routing.plan_for_dispatch(snapshot, truck, loading_duration_seconds=300)
```

| Статус | Действие в подборе |
| --- | --- |
| `ok` | Использовать `approach.duration_seconds` как длительность доезда до погрузки и `approach.distance_meters` как холостой пробег. `tow` содержит оценку перевозки. |
| `needs_clarification` | Запросить недостающие данные из `missing_fields`. Вызовов провайдера не было. |
| `no_route` | Исключить этот вариант и передать причину на уточнение, если допустимых вариантов не осталось. `failed_leg` указывает проблемное плечо. |
| `provider_error` | Обработать технический сбой по `reason`. Частичный результат подачи на сбое перевозки пригоден для диагностики. |

Фабрика сервиса выбрасывает `RoutingError(provider_not_configured)`, если для Yandex не задан ключ. Расчёт возвращает `RoutePlan` в память. Владение назначением и его запись относятся к модулю 2. [Снимок диспетчеризации](../module1/module2-handoff.md#dispatchsnapshot)

### Расчёт для списка кандидатов

[Подробный контракт: поля снимка и кандидатов, результат и пример для МС3](batch-contract.md)

МС3 запрашивает маршруты для всего списка одним вызовом. Каждый `RoutingCandidate` содержит `contractor_id` (UUID), `truck` (`TowTruck` с позицией и двумя профилями) и опциональный `truck_id` (строковый идентификатор машины). Если у подрядчика несколько машин, передавайте `truck_id` для каждой.

```python
from schemas.routing import RoutingCandidate

# filtered_trucks содержит (contractor_id, truck_id, truck) после обязательного отбора.
candidates = [
    RoutingCandidate(contractor_id=contractor_id, truck_id=truck_id, truck=truck)
    for contractor_id, truck_id, truck in filtered_trucks
]
candidates_with_routes = await routing.plan_for_candidates(
    snapshot, candidates, loading_duration_seconds=300,
)
```

Вызов выполняется внутри блока `async with create_routing_service(...)`, как в примере выше. Он возвращает ровно один `CandidateRoutePlan` на входную запись, сохраняя порядок. Каждый результат содержит те же идентификаторы и `plan` со статусом и деталями расчёта. При пустом списке результат тоже пустой.

При `ok` МС3 берёт время подачи из `eta_to_pickup_seconds`, а время перевозки — из `plan.tow.duration_seconds`. Если маршрут не рассчитан, `eta_to_pickup_seconds` равно `None`, а причина доступна в `plan`.

Внутри одного вызова одновременно рассчитываются маршруты максимум для трёх машин. Десять успешно рассчитанных кандидатов используют до двадцати запросов к Yandex. Бюджет на ключ и оставшееся время подбора учитывает вызывающий код.

## Демонстрация через API

1. Для локального или закрытого стенда задайте в `.env` `ROUTING_DEMO_ENABLED=true` и `ROUTING_PROVIDER=mock`. Запустите приложение по инструкции в README.
2. Из корня репозитория отправьте учебный пример с координатами Санкт-Петербурга.

```sh
curl -fsS -X POST http://localhost:8000/api/v1/routing/plan \
  -H 'Content-Type: application/json' \
  --data-binary @mock_data/sample_routing_request.json
```

Ожидаемый ответ содержит `status: "ok"` и оба плеча. Удалите `destination` из примера, чтобы увидеть `needs_clarification`. Неверный формат координат или профиля приводит к HTTP 422.

Для проверки живого провайдера задайте `ROUTING_PROVIDER=yandex` и передайте `YANDEX_ROUTER_API_KEY` через окружение приложения или локальный игнорируемый `.env`. Используйте ключ с доступом к режиму `truck`. Выполните тот же запрос. Ожидается `provider: "yandex"` и результат расчёта обоих плеч.

Офлайн-тесты модуля используют синтетические ответы Yandex и не расходуют лимит. Запустите их из каталога `app/`.

```sh
pixi run --locked python -B -m unittest discover -s tests -p 'test_routing.py' -v
```
