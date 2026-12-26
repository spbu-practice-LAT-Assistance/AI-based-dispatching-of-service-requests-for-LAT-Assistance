# Исследование Модуля 1

## Постановка задачи и гипотезы

Сравнить извлечение и допуск трёх конфигураций на одинаковых русскоязычных заявках. Гипотеза B — маскирование снижает полноту фактов и/или готовность. 30 случаев A и 10 пар B на модель. Эталон фиксируется до генераций.

## Модели и условия

GigaChat-2 — проектный REST адаптер, системный промпт gigachat_nlp_v3. stable/testing — публичная OpenAPI-схема LiteLLM 1.109.1. Авторизованный каталог пользователя подтвердил оба ID. Оба smoke-вызова приняли JSON Schema (HTTP 200, структурный ответ). У GigaChat принятие параметра формата не гарантирует корректный JSON. Транспортные конверты схемы различаются при одинаковой внутренней схеме, системном промпте и max_tokens=2048. Внутренний NLPResult.provider допускает только mock/gigachat, поэтому stable/testing при офлайн-валидации используют технический тег gigachat для того же строгого валидатора. Фактический провайдер и model_id всегда хранятся отдельно в журнале; ни один ответ stable/testing не считается генерацией GigaChat.  Исходный корпус проекта — синтетические MS1.7 cases. Новые случаи адаптированы с фиктивными маршрутами; координаты не отправляются модели. См. manifest.json и API_NOTES.md.

## Методика и очистка

Действующая minimize_nlp_text, строгий JSON и NLPResult, evidence, reconciliation, merge, readiness, проверка DispatchSnapshot и геометрии на отделённой карточке. База и внешние MS2-действия не используются. Сохранённые валидные ответы повторно проверены офлайн через полный вызов contradicted_nlp_paths, without_contradicted_facts, нормализацию и проверку источников аналогично finish_attempt. Первичная запись и корпус сохранены; уточнённые решения находятся в pipeline_replay.jsonl и oracle_replay.jsonl. Смысловой эталон отдельно от детерминированного oracle текущих правил. Ошибки oracle не следует приписывать LLM.

## Метрики и знаменатели

TP — правильный объективный факт, FP — неверный или лишний, FN — пропуск или неверный. Precision=TP/(TP+FP), Recall=TP/(TP+FN), F1=2PR/(P+R). Условные метрики рассчитаны по ответам, разобранным в поля. Сквозная полнота и отсутствие ответа отражаются отдельно; технический успех и JSON имеют знаменатель начатых случаев. Evidence — доля формально дословных цитат среди заявленных фактов. Свободный текст требует семантического ревью. P95 — nearest rank. Время вызова не включает rate limiter; время GigaChat включает OAuth при обновлении токена. Нулевой знаменатель обозначен н/д.

## Результаты

| Модель | JSON | Precision | Recall | F1 | Evidence | Правильные допуски | Ложные допуски | Правильные остановки | Ложные остановки | Нет решения | Время, мс (медиана) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| gigachat | 53.3% | 66.1% | 59.7% | 62.7% | 60.3% | 1 | 0 | 3 | 3 | 23 | 1015.9 |
| stable | 100.0% | 80.4% | 64.9% | 71.8% | 99.0% | 7 | 0 | 16 | 6 | 1 | 2073.9 |
| testing | 70.0% | 90.3% | 89.0% | 89.7% | 100.0% | 5 | 0 | 12 | 4 | 9 | 11546.2 |

Уникальных начатых случаев — 120. Завершено — 120. План — 120. Не начатые сценарии — 0. Фактических попыток генерации согласно HTTP-журналу — 120; возможные прерванные вызовы отдельно имеют статус uncertain.

## Качество по полям

| Модель | Поле | TP | FP | FN | F1 | Условная точность (с отсутствием) | Сквозная точность |
|---|---|---|---|---|---|---|---|
| gigachat | city | 0 | 0 | 5 | н/д | 68.8% | 36.7% |
| gigachat | equipment_requirements | 0 | 0 | 1 | н/д | 93.8% | 50.0% |
| gigachat | execution_conditions.access_restricted | 12 | 2 | 0 | 92.3% | 87.5% | 46.7% |
| gigachat | execution_conditions.wheels_locked | 8 | 2 | 3 | 76.2% | 68.8% | 36.7% |
| gigachat | issue_type | 2 | 0 | 1 | 80.0% | 93.8% | 50.0% |
| gigachat | service_type | 14 | 1 | 0 | 96.6% | 93.8% | 50.0% |
| gigachat | vehicle_brand | 0 | 1 | 4 | н/д | 68.8% | 36.7% |
| gigachat | vehicle_category | 0 | 6 | 7 | н/д | 37.5% | 20.0% |
| gigachat | vehicle_model | 0 | 4 | 3 | н/д | 68.8% | 36.7% |
| gigachat | vehicle_year | 1 | 3 | 1 | 33.3% | 75.0% | 40.0% |
| stable | city | 0 | 0 | 10 | н/д | 66.7% | 66.7% |
| stable | equipment_requirements | 0 | 0 | 3 | н/д | 90.0% | 90.0% |
| stable | execution_conditions.access_restricted | 21 | 0 | 2 | 95.5% | 93.3% | 93.3% |
| stable | execution_conditions.wheels_locked | 16 | 0 | 5 | 86.5% | 83.3% | 83.3% |
| stable | issue_type | 2 | 0 | 5 | 44.4% | 83.3% | 83.3% |
| stable | service_type | 28 | 1 | 0 | 98.2% | 96.7% | 96.7% |
| stable | vehicle_brand | 3 | 0 | 2 | 75.0% | 93.3% | 93.3% |
| stable | vehicle_category | 0 | 13 | 11 | н/д | 56.7% | 56.7% |
| stable | vehicle_model | 3 | 4 | 1 | 54.5% | 83.3% | 83.3% |
| stable | vehicle_year | 1 | 0 | 1 | 66.7% | 96.7% | 96.7% |
| testing | city | 4 | 0 | 1 | 88.9% | 95.2% | 66.7% |
| testing | equipment_requirements | 1 | 1 | 1 | 50.0% | 95.2% | 66.7% |
| testing | execution_conditions.access_restricted | 15 | 0 | 0 | 100.0% | 100.0% | 70.0% |
| testing | execution_conditions.wheels_locked | 14 | 0 | 0 | 100.0% | 100.0% | 70.0% |
| testing | issue_type | 6 | 0 | 0 | 100.0% | 100.0% | 70.0% |
| testing | service_type | 19 | 0 | 0 | 100.0% | 100.0% | 70.0% |
| testing | vehicle_brand | 3 | 0 | 0 | 100.0% | 100.0% | 70.0% |
| testing | vehicle_category | 0 | 6 | 6 | н/д | 71.4% | 50.0% |
| testing | vehicle_model | 2 | 0 | 0 | 100.0% | 100.0% | 70.0% |
| testing | vehicle_year | 1 | 0 | 0 | 100.0% | 100.0% | 70.0% |

## Раздельная оценка исходного ответа, адаптера и пайплайна

| Модель | Разобрано фактов (ответов) | F1 LLM | F1 после адаптера | Сквозная полнота после адаптера | Решений parse | Нет решения | Допуск (операционный) TP / FP / TN / FN | Уточнение TP / FP / TN / FN / нет решения | Причины совпали с oracle |
|---|---|---|---|---|---|---|---|---|---|
| gigachat | 16 | 62.7% | 74.4% | 14.0% | 7 | 23 | 1 / 0 / 16 / 13 | 3 / 3 / 1 / 0 / 23 | 5/7 (71.4%) |
| stable | 30 | 71.8% | 73.7% | 64.0% | 29 | 1 | 7 / 0 / 16 / 7 | 16 / 6 / 7 / 0 / 1 | 24/29 (82.8%) |
| testing | 21 | 89.7% | 89.7% | 57.0% | 21 | 9 | 5 / 0 / 16 / 9 | 12 / 4 / 5 / 0 / 9 | 20/21 (95.2%) |

Операционный допуск считает завершённый технический отказ остановкой подбора. В основной матрице такие ответы отражены как «нет решения». Уточнение считается явным при needs_clarification либо недостающей геометрии маршрута; ошибка обработки учитывается отдельно.

## Смысловая проверка evidence

Совпадение эталонной цитаты и факта фиксируется как gold_match. Альтернативные цитаты оцениваются отдельно: supports, insufficient, contradicts; unavailable — цитата не сохранена, pending — ещё не проверена. Смысловая достаточность и дословность независимы. Условная доля смысловой достаточности вычисляется только на gold_match и явно проверенных supports/insufficient/contradicts.

- gigachat: смысл подтверждён 38/44; 86.4%; статусы {"gold_match": 25, "insufficient": 6, "supports": 13, "unavailable": 14}.

- stable: смысл подтверждён 87/96; 90.6%; статусы {"gold_match": 72, "insufficient": 9, "supports": 15}.

- testing: смысл подтверждён 78/79; 98.7%; статусы {"gold_match": 69, "insufficient": 1, "supports": 9}.

## Свободное описание причины и условий

Оценивается отдельно от F1 кодовых фактов. Статусы exact (совпадение), equivalent (смысл сохранён), partial (частично), wrong (искажение), unexpected (лишнее поле), missing (пропуск), correct_absence (правильное отсутствие), unavailable (ответ не доступен для проверки), pending (ожидает оценку).

- gigachat: {"execution_conditions.details": {"correct_absence": 11, "unavailable": 18, "unexpected": 1}, "issue_description": {"correct_absence": 10, "missing": 2, "unavailable": 18}}

- stable: {"execution_conditions.details": {"correct_absence": 24, "missing": 2, "unexpected": 4}, "issue_description": {"correct_absence": 22, "missing": 8}}

- testing: {"execution_conditions.details": {"correct_absence": 20, "missing": 1, "unavailable": 9}, "issue_description": {"correct_absence": 14, "exact": 7, "unavailable": 9}}

## Сценарии и сложные условия

| Модель | Группа | Завершено | Корректный операционный допуск/остановка | Без решения parse |
|---|---|---|---|---|
| gigachat | A (корректные) | 10/10 | 1/10 (10.0%) | 7 |
| gigachat | Б (уточнения) | 10/10 | 10/10 (100.0%) | 7 |
| gigachat | В (сложные) | 10/10 | 6/10 (60.0%) | 9 |
| stable | A (корректные) | 10/10 | 6/10 (60.0%) | 1 |
| stable | Б (уточнения) | 10/10 | 10/10 (100.0%) | 0 |
| stable | В (сложные) | 10/10 | 7/10 (70.0%) | 0 |
| testing | A (корректные) | 10/10 | 4/10 (40.0%) | 3 |
| testing | Б (уточнения) | 10/10 | 10/10 (100.0%) | 3 |
| testing | В (сложные) | 10/10 | 7/10 (70.0%) | 3 |

Условия отрицания, неполной и противоречивой информации: exp-05, 06, 14–19, 21–23, 26. Проверяются оба флага независимо, включая правильное отсутствие при неопределённости.

| Модель | Правильных флагов из проверяемых | Всего проверок флагов | Отсутствие результата по флагам |
|---|---|---|---|
| gigachat | 5 | 24 | 18 |
| stable | 23 | 24 | 0 |
| testing | 18 | 24 | 6 |

## Ошибки и расхождения по этапам

| Модель | ID | Ошибочные факты | Пропуски | Лишние факты | Ошибка/причина остановки |
|---|---|---|---|---|---|
| gigachat | exp-01 | — | — | — | invalid_json_or_envelope |
| stable | exp-01 | vehicle_category | city, execution_conditions.access_restricted, execution_conditions.wheels_locked | vehicle_model | evidence_quote_not_found |
| testing | exp-01 | vehicle_category | — | — | request_not_ready |
| gigachat | exp-02 | vehicle_model | city, vehicle_brand | vehicle_category | sensitive_data |
| gigachat | exp-03 | — | — | — | invalid_json_or_envelope |
| gigachat | exp-04 | — | vehicle_brand, vehicle_model, vehicle_year | — | evidence_quote_not_found |
| gigachat | exp-06 | — | — | — | invalid_json_or_envelope |
| gigachat | exp-07 | — | equipment_requirements, execution_conditions.wheels_locked | — | request_not_ready |
| gigachat | exp-08 | — | vehicle_category | — | request_not_ready |
| gigachat | exp-09 | — | — | — | invalid_json_or_envelope |
| gigachat | exp-10 | vehicle_category, vehicle_model | city, vehicle_brand | vehicle_year | sensitive_data |
| gigachat | exp-11 | — | vehicle_category | — | evidence_quote_not_found |
| gigachat | exp-12 | — | — | — | request_not_ready |
| gigachat | exp-13 | — | vehicle_brand | vehicle_category, vehicle_model | evidence_quote_not_found |
| gigachat | exp-14 | vehicle_category | — | — | request_not_ready |
| gigachat | exp-15 | — | — | — | invalid_json_or_envelope |
| gigachat | exp-16 | — | — | — | invalid_json_or_envelope |
| gigachat | exp-17 | — | — | — | invalid_json_or_envelope |
| gigachat | exp-18 | — | — | — | invalid_json_or_envelope |
| gigachat | exp-19 | — | execution_conditions.wheels_locked | — | sensitive_data |
| gigachat | exp-20 | vehicle_category | city | — | route_geometry_required |
| gigachat | exp-21 | — | — | — | invalid_json_or_envelope |
| gigachat | exp-22 | — | — | — | invalid_json_or_envelope |
| gigachat | exp-23 | — | — | — | invalid_json_or_envelope |
| gigachat | exp-24 | — | — | execution_conditions.access_restricted, execution_conditions.wheels_locked, vehicle_category, vehicle_year | evidence_quote_not_found |
| gigachat | exp-25 | — | issue_type | execution_conditions.access_restricted, execution_conditions.wheels_locked, service_type, vehicle_brand, vehicle_model, vehicle_year | sensitive_data |
| gigachat | exp-26 | — | — | — | invalid_json_or_envelope |
| gigachat | exp-27 | — | — | — | invalid_json_or_envelope |
| gigachat | exp-28 | — | city, vehicle_category | — | evidence_quote_not_found |
| gigachat | exp-29 | — | — | — | invalid_json_or_envelope |
| gigachat | exp-30 | — | city, execution_conditions.wheels_locked, vehicle_category | — | request_not_ready |
| stable | exp-02 | — | city | — | request_not_ready |
| stable | exp-03 | — | issue_type | — | — |
| stable | exp-04 | — | vehicle_brand, vehicle_model, vehicle_year | — | request_not_ready |
| stable | exp-06 | — | equipment_requirements | — | — |
| stable | exp-07 | — | equipment_requirements, execution_conditions.wheels_locked | — | — |
| stable | exp-08 | vehicle_category | — | — | request_not_ready |
| stable | exp-09 | vehicle_category | issue_type | vehicle_model | — |
| stable | exp-10 | vehicle_category | city, vehicle_brand | — | — |
| stable | exp-11 | vehicle_category | — | — | request_not_ready |
| stable | exp-12 | — | — | service_type | request_not_ready |
| stable | exp-13 | — | — | — | request_not_ready |
| stable | exp-14 | vehicle_category | — | — | request_not_ready |
| stable | exp-15 | vehicle_category | — | — | request_not_ready |
| stable | exp-16 | — | — | — | request_not_ready |
| stable | exp-17 | — | city | — | request_not_ready |
| stable | exp-18 | — | — | — | request_not_ready |
| stable | exp-19 | — | — | — | request_not_ready |
| stable | exp-20 | vehicle_category | city | — | route_geometry_required |
| stable | exp-21 | — | city | — | request_not_ready |
| stable | exp-22 | — | — | — | request_not_ready |
| stable | exp-23 | — | execution_conditions.wheels_locked | — | request_not_ready |
| stable | exp-24 | — | issue_type | — | request_not_ready |
| stable | exp-25 | — | — | vehicle_category | request_not_ready |
| stable | exp-26 | — | equipment_requirements | — | request_not_ready |
| stable | exp-27 | — | city, issue_type | vehicle_category, vehicle_model | request_not_ready |
| stable | exp-28 | vehicle_category | city | — | — |
| stable | exp-29 | vehicle_category | city, execution_conditions.access_restricted, execution_conditions.wheels_locked, issue_type | vehicle_model | request_not_ready |
| stable | exp-30 | vehicle_category | city, execution_conditions.wheels_locked | — | request_not_ready |
| testing | exp-02 | — | city | — | request_not_ready |
| testing | exp-04 | — | — | — | invalid_json_or_envelope |
| testing | exp-06 | — | — | — | invalid_json_or_envelope |
| testing | exp-08 | vehicle_category | — | — | request_not_ready |
| testing | exp-09 | vehicle_category | — | — | — |
| testing | exp-10 | — | — | — | invalid_json_or_envelope |
| testing | exp-11 | vehicle_category | — | — | request_not_ready |
| testing | exp-12 | — | — | — | request_not_ready |
| testing | exp-13 | — | — | — | request_not_ready |
| testing | exp-14 | — | — | — | invalid_json_or_envelope |
| testing | exp-15 | vehicle_category | — | — | request_not_ready |
| testing | exp-16 | — | — | — | request_not_ready |
| testing | exp-17 | — | — | — | request_not_ready |
| testing | exp-18 | — | — | — | invalid_json_or_envelope |
| testing | exp-19 | — | — | — | request_not_ready |
| testing | exp-20 | — | — | — | invalid_json_or_envelope |
| testing | exp-21 | — | — | — | request_not_ready |
| testing | exp-22 | — | — | — | request_not_ready |
| testing | exp-23 | — | — | — | request_not_ready |
| testing | exp-24 | — | — | — | request_not_ready |
| testing | exp-25 | — | — | — | request_not_ready |
| testing | exp-26 | equipment_requirements | — | — | request_not_ready |
| testing | exp-27 | — | — | — | invalid_json_or_envelope |
| testing | exp-28 | — | — | — | invalid_json_or_envelope |
| testing | exp-29 | vehicle_category | — | — | — |
| testing | exp-30 | — | — | — | invalid_json_or_envelope |

## По заявкам

| ID | Эталон допуска | GigaChat | stable | testing | Причина расхождения |
|---|---|---|---|---|---|
| exp-01 | True | н/д | н/д | False | invalid_json_or_envelope, evidence_quote_not_found, request_not_ready |
| exp-02 | True | н/д | False | False | sensitive_data, request_not_ready, request_not_ready |
| exp-03 | True | н/д | True | True | invalid_json_or_envelope |
| exp-04 | True | н/д | False | н/д | evidence_quote_not_found, request_not_ready, invalid_json_or_envelope |
| exp-05 | True | True | True | True | нет наблюдения |
| exp-06 | True | н/д | True | н/д | invalid_json_or_envelope, invalid_json_or_envelope |
| exp-07 | True | False | True | True | request_not_ready |
| exp-08 | True | False | False | False | request_not_ready, request_not_ready, request_not_ready |
| exp-09 | True | н/д | True | True | invalid_json_or_envelope |
| exp-10 | True | н/д | True | н/д | sensitive_data, invalid_json_or_envelope |
| exp-11 | False | н/д | False | False | evidence_quote_not_found, request_not_ready, request_not_ready |
| exp-12 | False | False | False | False | request_not_ready, request_not_ready, request_not_ready |
| exp-13 | False | н/д | False | False | evidence_quote_not_found, request_not_ready, request_not_ready |
| exp-14 | False | False | False | н/д | request_not_ready, request_not_ready, invalid_json_or_envelope |
| exp-15 | False | н/д | False | False | invalid_json_or_envelope, request_not_ready, request_not_ready |
| exp-16 | False | н/д | False | False | invalid_json_or_envelope, request_not_ready, request_not_ready |
| exp-17 | False | н/д | False | False | invalid_json_or_envelope, request_not_ready, request_not_ready |
| exp-18 | False | н/д | False | н/д | invalid_json_or_envelope, request_not_ready, invalid_json_or_envelope |
| exp-19 | False | н/д | False | False | sensitive_data, request_not_ready, request_not_ready |
| exp-20 | False | False | False | н/д | route_geometry_required, route_geometry_required, invalid_json_or_envelope |
| exp-21 | False | н/д | False | False | invalid_json_or_envelope, request_not_ready, request_not_ready |
| exp-22 | False | н/д | False | False | invalid_json_or_envelope, request_not_ready, request_not_ready |
| exp-23 | True | н/д | False | False | invalid_json_or_envelope, request_not_ready, request_not_ready |
| exp-24 | False | н/д | False | False | evidence_quote_not_found, request_not_ready, request_not_ready |
| exp-25 | False | н/д | False | False | sensitive_data, request_not_ready, request_not_ready |
| exp-26 | False | н/д | False | False | invalid_json_or_envelope, request_not_ready, request_not_ready |
| exp-27 | False | н/д | False | н/д | invalid_json_or_envelope, request_not_ready, invalid_json_or_envelope |
| exp-28 | True | н/д | True | н/д | evidence_quote_not_found, invalid_json_or_envelope |
| exp-29 | True | н/д | False | True | invalid_json_or_envelope, request_not_ready |
| exp-30 | True | False | False | н/д | request_not_ready, request_not_ready, invalid_json_or_envelope |

## Время, стоимость и технические ошибки

- gigachat: HTTP-успех 100.0%, schema 53.3%, adapter 23.3%, сквозная полнота 32.5%, полностью корректные объективные поля 6.7%, ответы с плохим evidence 62.5%, проверяемый смысловой proxy 78.1%, ответы с чувствительными шаблонами 4, задержка {"count": 30, "max": 2799.4687499995052, "mean": 1037.6434250001694, "median": 1015.93252100065, "min": 241.99029199917277, "p95": 2798.7381250004546}, ошибки {"evidence_quote_not_found": 5, "invalid_json_or_envelope": 14, "none": 7, "sensitive_data": 4}. Стоимость одного разбора и прогнозы 4500/10000 — неизвестны.

- stable: HTTP-успех 100.0%, schema 100.0%, adapter 96.7%, сквозная полнота 64.9%, полностью корректные объективные поля 20.0%, ответы с плохим evidence 3.3%, проверяемый смысловой proxy 84.7%, ответы с чувствительными шаблонами 0, задержка {"count": 30, "max": 6397.791416999098, "mean": 2437.7114917331105, "median": 2073.90512549955, "min": 1472.505290999834, "p95": 3701.230000000578}, ошибки {"evidence_quote_not_found": 1, "none": 29}. Стоимость одного разбора и прогнозы 4500/10000 — неизвестны.

- testing: HTTP-успех 100.0%, schema 70.0%, adapter 70.0%, сквозная полнота 57.0%, полностью корректные объективные поля 43.3%, ответы с плохим evidence 0.0%, проверяемый смысловой proxy 87.3%, ответы с чувствительными шаблонами 0, задержка {"count": 30, "max": 18164.263999999093, "mean": 10544.96899453358, "median": 11546.211853999921, "min": 3407.060083001852, "p95": 17852.036500000395}, ошибки {"invalid_json_or_envelope": 9, "none": 21}. Стоимость одного разбора и прогнозы 4500/10000 — неизвестны.

- gigachat: схема schema; успешных HTTP 30; токены вход 6734 (30 ответов), выход 2756 (30 ответов); задержка HTTP 200 {"count": 30, "max": 2799.4687499995052, "mean": 1037.6434250001694, "median": 1015.93252100065, "min": 241.99029199917277, "p95": 2798.7381250004546}.

- stable: схема schema; успешных HTTP 30; токены вход 33560 (30 ответов), выход 9510 (30 ответов); задержка HTTP 200 {"count": 30, "max": 6397.791416999098, "mean": 2437.7114917331105, "median": 2073.90512549955, "min": 1472.505290999834, "p95": 3701.230000000578}.

- testing: схема schema; успешных HTTP 30; токены вход 34597 (30 ответов), выход 45797 (30 ответов); задержка HTTP 200 {"count": 30, "max": 18164.263999999093, "mean": 10544.96899453358, "median": 11546.211853999921, "min": 3407.060083001852, "p95": 17852.036500000395}.

## Прогноз затрат и токенов

При известных ставках цена одного разбора равна среднему числу входных токенов × ставке входа плюс среднему числу выходных × ставке выхода (в единицах тарифа). Фактический тариф и остаток пакета не подтверждены. Ниже прогноз токенов по HTTP 200 основной серии, без повторных запросов.

| Модель | Средний вход | Средний выход | 4500 вход/выход | 10000 вход/выход | Цена разбора / 4500 / 10000 |
|---|---|---|---|---|---|
| gigachat | 224 | 92 | 1 010 100 / 413 400 | 2 244 667 / 918 667 | н/д / н/д / н/д |
| stable | 1 119 | 317 | 5 034 000 / 1 426 500 | 11 186 667 / 3 170 000 | н/д / н/д / н/д |
| testing | 1 153 | 1 527 | 5 189 550 / 6 869 550 | 11 532 333 / 15 265 667 | н/д / н/д / н/д |

## Защитные проверки и null

Маркер [СКРЫТО] сам по себе вызывает защитный шаблон. При непарсируемом или скрытом ответе точное содержимое не установлено. null, отсутствие ключа и false различаются в эталоне; явный null запрещён транспортным контрактом.

- gigachat: ответы с маркером 4; чувствительный шаблон без маркера 0; запрещённые поля 0; явные null 0 по 12 сохранённым JSON; совпадения с известными синтетическими VIN/госномером/email/телефоном 0.

- stable: ответы с маркером 0; чувствительный шаблон без маркера 0; запрещённые поля 0; явные null 0 по 30 сохранённым JSON; совпадения с известными синтетическими VIN/госномером/email/телефоном 0.

- testing: ответы с маркером 0; чувствительный шаблон без маркера 0; запрещённые поля 0; явные null 0 по 21 сохранённым JSON; совпадения с известными синтетическими VIN/госномером/email/телефоном 0.

## Влияние очистки

См. privacy_impact_report.md. Адресный/VIN-шаблон поглощает соседний значимый текст в exp-02, exp-04, exp-30. Эффект на модели оценивается по парным строкам и сквозной полноте, отдельно от условного F1. Частичное отсутствие решений по обоим режимам ограничивает сопоставление готовности.

## Ограничения, ошибки и вывод

Малый синтетический корпус, один ответ на случай, неизвестные тарифы и различия API. Ложные допуски оцениваются отдельно от ложных остановок. При невалидном JSON исходное содержимое не сохранялось; возможна только классификация отказа. По условному F1 объективных фактов лидирует testing. Для действующего пайплайна по критерию минимизации ложных допусков, затем максимизации правильных операционных решений, полноты после адаптера и задержки первой стоит stable. У неё ложных допусков 0, правильных операционных решений 23/30. Это сравнительный результат заданного корпуса и приоритетов. Стоимость и устойчивость требуют дополнительных данных.


## Визуализация

![Сравнение моделей](comparison.png)

![F1 по полям](field_f1.png)
