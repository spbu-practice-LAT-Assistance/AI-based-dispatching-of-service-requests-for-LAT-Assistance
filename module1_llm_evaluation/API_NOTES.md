# Проверка документации API (24.12.2026)

## llm.ai-1ab.ru

Публичная [Swagger UI](https://llm.ai-1ab.ru/) вернула HTTP 200. В ней обнаружена [OpenAPI-схема](https://llm.ai-1ab.ru/openapi.json), успешно загруженная отдельно. `info.title=LiteLLM API`, `info.version=1.109.1`. Проверены следующие операции:

- `POST /v1/chat/completions` — OpenAI-compatible messages, обязательные model и messages, параметры stream, max_tokens, temperature, response_format (объект), num_retries.
- `GET /v1/models` — каталог доступных идентификаторов с ключом.
- В примере операции указана авторизация `Authorization: Bearer <key>`. Схема security отдельно содержит `x-litellm-api-key`. Используется документированный пример Bearer. 
- Общее ограничение 2 запроса в минуту, интервал 33 секунды между всеми запросами с ключом. Файл состояния общий для обеих конфигураций stable/testing.

## GigaChat

Проектный REST адаптер использует `https://api.giga.chat/v1/chat/completions`, OAuth Basic с `RqUID`, scope и Bearer access token. По умолчанию выбран GigaChat-2. [Авторизация](https://developers.sber.ru/docs/ru/gigachat/api/reference/rest/gigachat-api), [квоты](https://developers.sber.ru/docs/ru/gigachat/limitations), [тарифы физлиц](https://developers.sber.ru/docs/ru/gigachat/tariffs/individual-tariffs), [тарифы юрлиц](https://developers.sber.ru/docs/ru/gigachat/tariffs/legal-tariffs). Последовательное выполнение соответствует одному потоку для физлиц. Публичные тарифы зависят от договора, действующего пакета и типа доступа, поэтому фактическая стоимость ключа неизвестна.

## Авторизованные smoke-тесты

Пользователь подтвердил HTTP 200 `GET /v1/models` и точные ID `stable`, `testing`, наряду с другими доступными моделями. Обе экспериментальные конфигурации получили HTTP 200 при `response_format.type=json_schema` (OpenAI-конверт той же проектной схемы). Оба ответа разобраны по схеме. Stable на exp-01 не прошла проверку evidence (`evidence_quote_not_found`); testing прошла адаптер и пайплайн. Режим prompt не потребовался. Это проверка фактического принятия и наблюдаемого результата, без вывода о гарантированном строгом ограничении генерации.

GigaChat использует фактический ID `GigaChat-2`. Первый OAuth-вызов завершился ошибкой конфигурации TLS до отправки генерации. После подключения имеющегося у пользователя `../certificates/russian_trusted_root_ca_pem.crt` проверка TLS успешно прошла (без отключения верификации), генерация exp-01 вернула HTTP 200 и не прошла JSON-проверку. Первая отправленная генерация засчитана в эксперимент, повторов успешных HTTP-вызовов не выполнялось.
