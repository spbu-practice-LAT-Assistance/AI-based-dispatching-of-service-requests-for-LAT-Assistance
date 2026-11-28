# МС2 → МС4 → МС3. Контракт расчёта маршрутов для списка кандидатов

МС2 отбирает совместимые машины и вызывает МС4 один раз на заявку. МС4 возвращает один результат на каждую входную запись в том же порядке. Для МС3 из результатов можно собрать список той же длины с идентификаторами, статусами и временем до клиента.

## 1. Сигнатура вызова

```python
async def plan_for_candidates(
    self,
    snapshot: DispatchSnapshot,
    candidates: Sequence[RoutingCandidate],
    *,
    loading_duration_seconds: int = 0,
) -> list[CandidateRoutePlan]:
    ...
```

Это метод `RoutingService` внутри приложения. МС2 передаёт типизированные Python-объекты. JSON из внешнего источника сначала преобразуется в `RoutingCandidate` средствами Pydantic. Демонстрационный HTTP-метод `POST /api/v1/routing/plan` рассчитывает одну машину.

`loading_duration_seconds` — одно значение для всего вызова. Это целое число от 0 до 86 400 секунд. Оно сдвигает прогнозируемое время выезда после погрузки и влияет на оценку перевозки.

## 2. Снимок заявки `snapshot`

МС2 получает `DispatchSnapshot` от МС1 через `await request_dispatch.claim_dispatch(request_id)`, где `request_dispatch` — экземпляр `RequestDispatchService`. Успешный вызов фиксирует статус `dispatching`. Снимок получают **один раз на заявку**, затем передают целиком во все расчёты для этой ревизии. При повторном вызове после успешного допуска МС1 возвращает ошибку `dispatch_already_started`.

| Поле `DispatchSnapshot` | Тип | Для чего нужно |
| --- | --- | --- |
| `id` | `UUID` | Идентификатор заявки, по которому МС2 связывает расчёты и подбор |
| `revision`, `validated_revision` | `int` | Ревизия заявки и ревизия, прошедшая проверку МС1 |
| `status` | `RequestStatus.DISPATCHING` | Состояние заявки после успешного допуска |
| `service_type` | `"towing"` | Вид услуги для текущего сценария |
| `city`, `location_address`, `destination_address` | `str` | Город и адреса для подбора и проверки зоны |
| `vehicle_category` | `str` | Категория перевозимого автомобиля для фильтров МС2 |
| `execution_conditions` | `DispatchConditions` | `wheels_locked: bool`, `access_restricted: bool`, `details: str \| None` |
| `equipment_requirements` | `tuple[str, ...] \| None` | Требования заявки к оборудованию |
| `location_lat`, `location_lon` | `float \| None` в каждом поле | Широта и долгота места погрузки. МС4 читает эту пару как `pickup` |
| `destination_lat`, `destination_lon` | `float \| None` в каждом поле | Широта и долгота места разгрузки. МС4 читает эту пару как `destination` |

МС4 использует для географии заявки четыре поля координат. Для успешного расчёта обе пары должны быть заполнены. Формат — WGS84 в десятичных градусах, широта от −90 до 90, долгота от −180 до 180. Если пара неполная или в ней недопустимое число, МС4 отмечает соответствующую точку в `missing_fields` и возвращает `needs_clarification` для каждой входной машины без запросов к Яндексу. Адрес из снимка не геокодируется. [Определение DispatchSnapshot](../../app/services/request_dispatch.py) · [Контракт МС1](../module1/module2-handoff.md#dispatchsnapshot)

## 3. Список `candidates`

Один элемент списка — **один конкретный эвакуатор**, уже прошедший фильтры МС2. Если у подрядчика подходят две машины, передаются две записи с одинаковым `contractor_id` и разными `truck_id`.

| Поле | Тип | Требование |
| --- | --- | --- |
| `contractor_id` | `UUID` | Обязательный ID исполнителя. При валидации из JSON допустима строка UUID |
| `truck_id` | `str \| None` | ID машины. Схема допускает `None`. Различные машины одного исполнителя нужно различать по этому полю |
| `truck` | `TowTruck` | Обязательный объект с данными конкретной машины |
| `truck.position` | `RoutePoint \| None` | Для расчёта нужны `latitude` и `longitude` в WGS84. Это текущая точка эвакуатора, общая точка погрузки берётся из заявки |
| `truck.empty_profile` | `TruckProfile \| None` | Фактические параметры эвакуатора до погрузки |
| `truck.loaded_profile` | `TruckProfile \| None` | Фактические параметры эвакуатора после погрузки, с учётом перевозимого автомобиля |

В обоих объектах `TruckProfile` обязательны `weight_t` (фактическая масса, тонны) и `height_m`, `width_m`, `length_m` (габариты, метры). Опциональны `max_weight_t` (разрешённая максимальная масса) и `axle_weight_t` (фактическая нагрузка на ось), оба в тоннах. Числа должны быть конечными и положительными. Если `max_weight_t` указан, фактическая масса не должна быть больше него. Нагрузка на ось не может превышать фактическую массу.

Координаты и числовые параметры передаются числами. Пропущенная позиция или целиком отсутствующий профиль приводят к `needs_clarification` для кандидата. Если передан неполный объект профиля, строка вместо числа или неверный UUID, Pydantic отклоняет данные на этапе создания модели. Чтобы представить неизвестный профиль, передайте `None` или опустите это поле.

### Пример входного списка и вызова

Здесь `snapshot` уже получен от МС1, а `routing` открыт через `async with create_routing_service(...)`. Пример показывает одну запись. Для десяти машин передаётся список из десяти таких объектов.

```python
from schemas.routing import RoutingCandidate

candidates = [
    RoutingCandidate.model_validate({
        "contractor_id": "00000000-0000-4000-8000-000000000001",
        "truck_id": "truck-01",
        "truck": {
            "position": {"latitude": 59.9732, "longitude": 30.4023},
            "empty_profile": {
                "weight_t": 3.2, "height_m": 2.6, "width_m": 2.2, "length_m": 6.5,
            },
            "loaded_profile": {
                "weight_t": 4.7, "height_m": 3.2, "width_m": 2.2, "length_m": 6.5,
                "max_weight_t": 5.0,
            },
        },
    }),
]

results = await routing.plan_for_candidates(
    snapshot, candidates, loading_duration_seconds=300,
)
```

## 4. Результат МС4

При завершившемся расчёте `len(results) == len(candidates)` и `results[i]` относится к `candidates[i]`, независимо от порядка, в котором Яндекс ответил. Пустой вход даёт `[]`. МС4 сохраняет идентификаторы, не сортирует и не удаляет кандидатов по результату маршрутизации.

| Поле `CandidateRoutePlan` | Тип | Значение |
| --- | --- | --- |
| `contractor_id` | `UUID` | Исходный ID исполнителя |
| `truck_id` | `str \| None` | Исходный ID машины |
| `plan` | `RoutePlan` | Статус, детали обоих плеч и причина, если расчёт не завершился успешно |
| `eta_to_pickup_seconds` | `float \| None` | Только при `plan.status == "ok"` содержит `plan.approach.duration_seconds`. В остальных случаях `None` |

`plan.approach` — подача порожнего эвакуатора, `plan.tow` — перевозка загруженного. В рассчитанном плече есть `distance_meters`, `duration_seconds`, `profile` и опциональный `traffic_type`. Поле `plan.provider` показывает, откуда взялся результат: `yandex` или учебный `mock`. ETA подачи измеряет время поездки до клиента в секундах. Сюда не входят ожидание ответа на предложение, погрузка и перевозка.

| `plan.status` | Что получает МС2 и как читать ETA |
| --- | --- |
| `ok` | Оба плеча рассчитаны. Числовое ETA можно передать в динамический рейтинг |
| `needs_clarification` | Отсутствующие точки или профили перечислены в `plan.missing_fields`. ETA равно `None` |
| `no_route` | Яндекс не построил одно из плеч. `plan.failed_leg` указывает `approach` или `tow`. ETA равно `None` |
| `provider_error` | Технический сбой. `plan.reason` содержит код, например `provider_timeout` или `provider_rate_limited`. ETA равно `None` |

`plan.missing_fields` может содержать `pickup`, `destination`, `truck.position`, `truck.empty_profile` и `truck.loaded_profile`. Если подача рассчиталась, а перевозка завершилась ошибкой, `plan.approach` может быть заполнен для диагностики. `eta_to_pickup_seconds` всё равно будет `None`. Если ключ Яндекса отсутствует, фабрика сервиса выбрасывает `RoutingError` с причиной `provider_not_configured` до начала расчёта.

## 5. Список для МС3

Вызывающий код формирует список для Ромы из результатов МС4. Этот пример сохраняет исходный порядок и все позиции. `routing_status` — имя поля в этой проекции для модуля рейтинга. В объекте МС4 статус доступен как `result.plan.status`.

```python
rating_inputs = [
    {
        "contractor_id": str(result.contractor_id),
        "truck_id": result.truck_id,
        "routing_status": result.plan.status.value,
        "eta_to_pickup_seconds": result.eta_to_pickup_seconds,
    }
    for result in results
]
```

МС3 использует числовое ETA для динамической оценки. `None` означает отсутствие пригодного результата и при сериализации становится `null`. Передача этого списка в МС3 выполняется вызывающим кодом. Для обработки причин МС2 использует полный `plan`.

**Квота.** Один вызов с десятью кандидатами может сделать до двадцати запросов к Яндексу, по два на машину. Внутри одного пакета одновременно рассчитываются маршруты максимум для трёх машин. При статусе `needs_clarification` запросов для этой машины нет. Суточный бюджет на ключ и общий срок подбора учитывает МС2.

[Схемы входа и выхода](../../app/schemas/routing.py) · [Код пакетного метода](../../app/services/routing.py) · [Как настроить и создать сервис](routing.md#контракт-с-модулем-2)
