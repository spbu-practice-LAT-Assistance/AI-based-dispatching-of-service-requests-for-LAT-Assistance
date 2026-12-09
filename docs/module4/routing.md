# Модуль 4. Маршрутизация городской эвакуации

Модуль рассчитывает маршрут от текущей точки эвакуатора до места погрузки (`approach`) и маршрут от места погрузки до места назначения (`tow`). Для каждого плеча возвращаются метры, секунды, профиль техники и тип данных о пробках, если он известен.

## Вход и расчёт

- Координаты подачи, погрузки и разгрузки передаются как пары `latitude` и `longitude` в WGS84. Адреса должны быть преобразованы в подтверждённые координаты до вызова.
- `truck.empty_profile` и `truck.loaded_profile` содержат фактическую массу (`weight_t`) в тоннах и габариты в метрах. Дополнительно можно передать разрешённую максимальную массу (`max_weight_t`) и фактическую нагрузку на ось (`axle_weight_t`). Профиль с грузом включает габариты и массу всей загруженной техники.
- Адаптер Yandex Router API выполняет отдельный запрос с `mode=truck` для каждого плеча. Выезд на перевозку рассчитывается по времени подачи и `loading_duration_seconds` (по умолчанию 0). Расстояние и время складываются из шагов ответа провайдера. [Формат запроса](https://yandex.ru/maps-api/docs/router-api/request.html) · [Формат ответа](https://yandex.ru/maps-api/docs/router-api/response.html)
- Адаптер OpenRouteService запрашивает `driving-hgv` с `vehicle_type=hgv` для каждого плеча. В ограничения передаются фактическая масса, габариты и нагрузка на ось при наличии. `max_weight_t` используется при проверке профиля. Оценка времени по OpenStreetMap не учитывает пробки и плановое время выезда. Применённые ограничения зависят от полноты данных OpenStreetMap. [Параметры грузового профиля](https://giscience.github.io/openrouteservice/api-reference/endpoints/directions/routing-options#options-profile-params-restrictions).
- Один расчёт для одного кандидата выполняет до двух запросов к внешнему провайдеру без автоматических повторов. Локальный `mock` использует расстояние по прямой и фиксированную скорость для воспроизводимых примеров. Он не проверяет ограничения дорог.

## Внутренний интерфейс маршрутизации

Сервис умеет рассчитать маршрут одного кандидата по снимку заявки и профилям техники. В текущем приложении этот метод используется отдельным алгоритмом динамического рейтинга. Основной каскад назначений работает с mock-ранжированием без маршрутного ETA. Для подключения пакетного расчёта команде предстоит согласовать роль вызывающего модуля и бюджет запроса. [Пакетный маршрутный ETA](../integration-backlog.md#batch-eta).

```python
from services.routing import create_configured_routing_service

async with create_configured_routing_service(settings) as routing:
    plan = await routing.plan_for_dispatch(snapshot, truck, loading_duration_seconds=300)
```

| Статус | Как использовать результат |
| --- | --- |
| `ok` | Использовать `approach.duration_seconds` как длительность доезда до погрузки и `approach.distance_meters` как холостой пробег. `tow` содержит оценку перевозки. |
| `needs_clarification` | Запросить недостающие данные из `missing_fields`. Вызовов провайдера не было. |
| `no_route` | Исключить этот вариант и передать причину на уточнение, если допустимых вариантов не осталось. `failed_leg` указывает проблемное плечо. |
| `provider_error` | Обработать технический сбой по `reason`. Частичный результат подачи на сбое перевозки пригоден для диагностики. |

Фабрика сервиса выбрасывает `RoutingError(provider_not_configured)`, если для выбранного внешнего провайдера не задан ключ. Расчёт возвращает `RoutePlan` в память. Владение назначением и его запись относятся к модулю 2. [Снимок диспетчеризации](../module1/module2-handoff.md#dispatchsnapshot)

## Демонстрация через API

1. Запустите локальный стенд с `ROUTING_DEMO_ENABLED=true` и `ROUTING_PROVIDER=mock`. В [интеграционном quickstart](../quickstart.md#integration-demo) используется порт 18000. В примере ниже указан стандартный порт 8000, замените его в URL при другом локальном порте.
2. Из корня репозитория отправьте учебный пример с координатами Санкт-Петербурга.

```sh
curl -fsS -X POST http://localhost:8000/api/v1/routing/plan \
  -H 'Content-Type: application/json' \
  --data-binary @mock_data/sample_routing_request.json
```

Ожидаемый ответ содержит `status: "ok"` и оба плеча. Удалите `destination` из примера, чтобы увидеть `needs_clarification`. Неверный формат координат или профиля приводит к HTTP 422.

Адаптер Yandex рассчитан на отдельный сценарий с `ROUTING_PROVIDER=yandex` и ключом `YANDEX_ROUTER_API_KEY` с доступом к режиму `truck`. Живой провайдер не входил в контрольный прогон учебного профиля.

Для проверки OpenRouteService задайте `ROUTING_PROVIDER=openrouteservice` и `ROUTING_DEMO_ENABLED=true`. Передайте `OPENROUTESERVICE_API_KEY` через окружение приложения или локальный игнорируемый `.env`. `OPENROUTESERVICE_TIMEOUT_SECONDS` ограничивает длительность запроса одного плеча, по умолчанию пять секунд. Повторите запрос с учебным примером Санкт-Петербурга. При успехе ответ содержит `provider: "openrouteservice"` и оба плеча. Отсутствие грузового маршрута возвращает `no_route`. Тайм-аут и исчерпание квоты возвращают `provider_error` с причиной `provider_timeout` или `provider_rate_limited`. [Ключ и квоты HeiGIT](https://account.heigit.org/info/plans).

Офлайн-тесты модуля используют синтетические ответы Yandex и OpenRouteService. Запустите их из каталога `app/`.

```sh
pixi run --locked python -B -m unittest discover -s tests -p 'test_routing.py' -v
```
