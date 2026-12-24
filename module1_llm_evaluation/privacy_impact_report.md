# Влияние очистки персональных данных

Локальный анализ потери эталонных цитат и парные результаты. Только синтетические идентификаторы; телефон с несуществующим кодом +0, email в .invalid, VIN/номер — фиктивные маркеры.

| ID | Исходный текст | После очистки | Потерянные сведения | До / после по моделям | Готовность oracle после |
|---|---|---|---|---|---|
| exp-02 | машинку на эвакуатор, увезите пжлст. Адрес подачи: СПБ, макет причала Ноль; это шкода octavia 2017 года выпуска. | машинку на эвакуатор, увезите пжлст. [СКРЫТО]; это шкода octavia 2017 года выпуска. | city | gigachat: н/д/н/д; stable: н/д/False; testing: н/д/False | False |
| exp-04 | Тема: перемещение машины<br>Коллеги, согласована эвакуация, прошу подать платформу. VIN: SYNTHETIC-VIN-VOID, машина 2020 года выпуска, Nissan X-Trail; Все колёса вращаются. Снаружи к машине свободный подъезд. | Тема: перемещение машины<br>Коллеги, согласована эвакуация, прошу подать платформу. [СКРЫТО]; Все колёса вращаются. Снаружи к машине свободный подъезд. | vehicle_brand, vehicle_model, vehicle_year | gigachat: н/д/н/д; stable: False/False; testing: н/д/н/д | False |
| exp-06 | Подтверждаем вывоз машины эвакуатором. На месте сообщают: колёса заблокированы, подъезд открытый. Подкатные тележки согласованы.<br>Телефон: +0 (000) 000-00-00; | Подтверждаем вывоз машины эвакуатором. На месте сообщают: колёса заблокированы, подъезд открытый. Подкатные тележки согласованы.<br>[СКРЫТО]; | нет утраты эталонной цитаты | gigachat: н/д/н/д; stable: True/True; testing: True/н/д | True |
| exp-09 | эвакуируйте фургон, пожалуйста: топливо закончилось. Это именно грузовой автомобиль.<br>Email: fixture@example.invalid; | эвакуируйте фургон, пожалуйста: топливо закончилось. Это именно грузовой автомобиль.<br>Email: [СКРЫТО]; | нет утраты эталонной цитаты | gigachat: True/н/д; stable: True/True; testing: н/д/True | True |
| exp-10 | Клиент в Москве. Машина стоит в Казани. Везти в Самару. Нужен эвакуатор для легковой машины Лада Vesta. Колёса свободны, подъезд свободен.<br>Адрес: макет дока; | Клиент в Москве. Машина стоит в Казани. Везти в Самару. Нужен эвакуатор для легковой машины Лада Vesta. Колёса свободны, подъезд свободен.<br>[СКРЫТО]; | нет утраты эталонной цитаты | gigachat: н/д/н/д; stable: True/True; testing: н/д/н/д | True |
| exp-18 | Нужен эвакуатор. Колёса свободны. Въезд ограничен по высоте. Нужна низкая техника.<br>Адрес: макет арки; | Нужен эвакуатор. Колёса свободны. Въезд ограничен по высоте. Нужна низкая техника.<br>[СКРЫТО]; | нет утраты эталонной цитаты | gigachat: н/д/н/д; stable: False/False; testing: False/н/д | False |
| exp-23 | Клиент: Если бы подъезд был перекрыт, нужны были бы тележки. Но сейчас проезд свободен и все колёса свободно крутятся. Пришлите эвакуатор.<br>Email: fixture@example.invalid; | Клиент: Если бы подъезд был перекрыт, нужны были бы тележки. Но сейчас проезд свободен и все колёса свободно крутятся. Пришлите эвакуатор.<br>Email: [СКРЫТО]; | нет утраты эталонной цитаты | gigachat: н/д/н/д; stable: False/False; testing: False/False | False |
| exp-28 | Нужна эвакуация в Курске.<br>Адрес подачи: макет павильона Фонарь;<br>Место назначения: тренировочный док Мозаика;<br>Оба колеса свободно крутятся, подъезд свободен. Везём мотоцикл.<br>Телефон: +0 (000) 000-00-00; | Нужна эвакуация в Курске.<br>[СКРЫТО];<br>[СКРЫТО];<br>Оба колеса свободно крутятся, подъезд свободен. Везём мотоцикл.<br>[СКРЫТО]; | нет утраты эталонной цитаты | gigachat: н/д/н/д; stable: True/True; testing: н/д/н/д | True |
| exp-29 | Прошу подать эвакуатор для легковой машины.<br>VIN: SYNTHETIC-VIN-VOID<br>Госномер: TEST-PLATE-VOID<br>После столкновения выехать не могу.<br>Email: fixture@example.invalid;<br>Машина в Омске. Колёса свободны, подъезд свободен. | Прошу подать эвакуатор для легковой машины.<br>[СКРЫТО]<br>[СКРЫТО]<br>После столкновения выехать не могу.<br>Email: [СКРЫТО];<br>Машина в Омске. Колёса свободны, подъезд свободен. | нет утраты эталонной цитаты | gigachat: н/д/н/д; stable: False/False; testing: н/д/True | True |
| exp-30 | Нужен эвакуатор для легковой машины. Адрес подачи: город Рязань, учебный макет, колёса свободны; Подъезд свободен. Телефон: +0 (000) 000-00-00; | Нужен эвакуатор для легковой машины. [СКРЫТО]; Подъезд свободен. [СКРЫТО]; | city, execution_conditions.wheels_locked | gigachat: False/False; stable: True/False; testing: True/н/д | False |

## Изменение метрик (после минус до, п.п.)

| Модель | Завершено пар | Пар с оцениваемыми полями в обеих версиях | Δ F1 | Δ сквозной полноты | Δ evidence | Δ точности допуска |
|---|---|---|---|---|---|---|
| gigachat | 10/10 | 5 | -5.3 | -8.51 | -5.56 | -10.0 |
| stable | 10/10 | 10 | -4.05 | -6.38 | 0.0 | -10.0 |
| testing | 10/10 | 1 | 0.98 | 2.13 | 0.0 | -10.0 |

F1 условный: невалидные ответы исключены из его знаменателя. Сквозная полнота учитывает ожидаемые факты и при отсутствии ответа. При различии числа оцениваемых ответов до и после особенно важна общая подвыборка пар и сквозная полнота.

- gigachat, завершённых пар 10: {"F1": {"after": 0.5652173913043479, "before": 0.6181818181818182, "delta_pp": -5.3}, "JSON": {"after": 0.5, "before": 0.6, "delta_pp": -10.0}, "Precision": {"after": 0.7222222222222222, "before": 0.7083333333333334, "delta_pp": 1.39}, "Recall": {"after": 0.4642857142857143, "before": 0.5483870967741935, "delta_pp": -8.41}, "evidence": {"after": 0.6111111111111112, "before": 0.6666666666666666, "delta_pp": -5.56}, "полнота адаптера": {"after": 0.0425531914893617, "before": 0.10638297872340426, "delta_pp": -6.38}, "получено решение допуска": {"after": 0.09999999999999998, "before": 0.19999999999999996, "delta_pp": -10.0}, "сквозная полнота": {"after": 0.2765957446808511, "before": 0.3617021276595745, "delta_pp": -8.51}, "точность допуска": {"after": 0.0, "before": 0.1, "delta_pp": -10.0}}

  Общая подвыборка, где оба ответа допускают оценку полей (5 пар): {"F1": {"after": 0.5652173913043479, "before": 0.6122448979591837, "delta_pp": -4.7}, "JSON": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "Precision": {"after": 0.7222222222222222, "before": 0.7142857142857143, "delta_pp": 0.79}, "Recall": {"after": 0.4642857142857143, "before": 0.5357142857142857, "delta_pp": -7.14}, "evidence": {"after": 0.6111111111111112, "before": 0.6190476190476191, "delta_pp": -0.79}, "полнота адаптера": {"after": 0.07142857142857142, "before": 0.10714285714285714, "delta_pp": -3.57}, "получено решение допуска": {"after": 0.19999999999999996, "before": 0.19999999999999996, "delta_pp": 0.0}, "сквозная полнота": {"after": 0.4642857142857143, "before": 0.5357142857142857, "delta_pp": -7.14}, "точность допуска": {"after": 0.0, "before": 0.0, "delta_pp": 0.0}}

- stable, завершённых пар 10: {"F1": {"after": 0.65, "before": 0.6904761904761905, "delta_pp": -4.05}, "JSON": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "Precision": {"after": 0.7878787878787878, "before": 0.7837837837837838, "delta_pp": 0.41}, "Recall": {"after": 0.5531914893617021, "before": 0.6170212765957447, "delta_pp": -6.38}, "evidence": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "полнота адаптера": {"after": 0.5531914893617021, "before": 0.5319148936170213, "delta_pp": 2.13}, "получено решение допуска": {"after": 1.0, "before": 0.9, "delta_pp": 10.0}, "сквозная полнота": {"after": 0.5531914893617021, "before": 0.6170212765957447, "delta_pp": -6.38}, "точность допуска": {"after": 0.5, "before": 0.6, "delta_pp": -10.0}}

  Общая подвыборка, где оба ответа допускают оценку полей (10 пар): {"F1": {"after": 0.65, "before": 0.6904761904761905, "delta_pp": -4.05}, "JSON": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "Precision": {"after": 0.7878787878787878, "before": 0.7837837837837838, "delta_pp": 0.41}, "Recall": {"after": 0.5531914893617021, "before": 0.6170212765957447, "delta_pp": -6.38}, "evidence": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "полнота адаптера": {"after": 0.5531914893617021, "before": 0.5319148936170213, "delta_pp": 2.13}, "получено решение допуска": {"after": 1.0, "before": 0.9, "delta_pp": 10.0}, "сквозная полнота": {"after": 0.5531914893617021, "before": 0.6170212765957447, "delta_pp": -6.38}, "точность допуска": {"after": 0.5, "before": 0.6, "delta_pp": -10.0}}

- testing, завершённых пар 10: {"F1": {"after": 0.8484848484848485, "before": 0.8387096774193549, "delta_pp": 0.98}, "JSON": {"after": 0.4, "before": 0.4, "delta_pp": 0.0}, "Precision": {"after": 0.875, "before": 0.8125, "delta_pp": 6.25}, "Recall": {"after": 0.8235294117647058, "before": 0.8666666666666667, "delta_pp": -4.31}, "evidence": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "полнота адаптера": {"after": 0.2978723404255319, "before": 0.2765957446808511, "delta_pp": 2.13}, "получено решение допуска": {"after": 0.4, "before": 0.4, "delta_pp": 0.0}, "сквозная полнота": {"after": 0.2978723404255319, "before": 0.2765957446808511, "delta_pp": 2.13}, "точность допуска": {"after": 0.2, "before": 0.3, "delta_pp": -10.0}}

  Общая подвыборка, где оба ответа допускают оценку полей (1 пар): {"F1": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "JSON": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "Precision": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "Recall": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "evidence": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "полнота адаптера": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "получено решение допуска": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "сквозная полнота": {"after": 1.0, "before": 1.0, "delta_pp": 0.0}, "точность допуска": {"after": 0.0, "before": 0.0, "delta_pp": 0.0}}

## Сопоставление каждой пары и причин расхождения

| Модель | ID | Факты до (TP/ошибка/пропуск/лишний) | Факты после | Дословное evidence до/после | Parse до/после | Допуск до/после | Уточнение до/после |
|---|---|---|---|---|---|---|---|
| gigachat | exp-02 | 2/0/3/2 | 2/1/2/1 | 3/4 → 3/4 | нет решения → нет решения | нет решения → нет решения | нет решения → нет решения |
| gigachat | exp-04 | 4/0/2/1 | 3/0/3/0 | 1/5 → 0/3 | нет решения → нет решения | нет решения → нет решения | нет решения → нет решения |
| gigachat | exp-06 | invalid_json_or_envelope | invalid_json_or_envelope | н/д → н/д | нет решения → нет решения | нет решения → нет решения | нет решения → нет решения |
| gigachat | exp-09 | 2/1/0/0 | invalid_json_or_envelope | 3/3 → н/д | parsed → нет решения | True → нет решения | False → нет решения |
| gigachat | exp-10 | 3/2/2/1 | 3/2/2/1 | 4/6 → 4/6 | нет решения → нет решения | нет решения → нет решения | нет решения → нет решения |
| gigachat | exp-18 | invalid_json_or_envelope | invalid_json_or_envelope | н/д → н/д | нет решения → нет решения | нет решения → нет решения | нет решения → нет решения |
| gigachat | exp-23 | invalid_json_or_envelope | invalid_json_or_envelope | н/д → н/д | нет решения → нет решения | нет решения → нет решения | нет решения → нет решения |
| gigachat | exp-28 | 3/0/2/0 | 3/0/2/0 | 2/3 → 2/3 | нет решения → нет решения | нет решения → нет решения | нет решения → нет решения |
| gigachat | exp-29 | invalid_json_or_envelope | invalid_json_or_envelope | н/д → н/д | нет решения → нет решения | нет решения → нет решения | нет решения → нет решения |
| gigachat | exp-30 | 3/0/2/0 | 2/0/3/0 | 3/3 → 2/2 | needs_clarification → needs_clarification | False → False | True → True |



Переходы допуска для gigachat: нет решения → нет решения: 8, True → нет решения: 1, False → False: 1.

| stable | exp-02 | 4/0/1/0 | 4/0/1/0 | 5/5 → 4/4 | нет решения → needs_clarification | нет решения → False | нет решения → True |
| stable | exp-04 | 4/0/2/0 | 3/0/3/0 | 4/4 → 3/3 | needs_clarification → needs_clarification | False → False | True → True |
| stable | exp-06 | 3/0/1/0 | 3/0/1/0 | 3/3 → 3/3 | parsed → parsed | True → True | False → False |
| stable | exp-09 | 1/1/1/2 | 1/1/1/1 | 4/4 → 3/3 | parsed → parsed | True → True | False → False |
| stable | exp-10 | 3/1/3/1 | 4/1/2/0 | 5/5 → 5/5 | parsed → parsed | True → True | False → False |
| stable | exp-18 | 3/0/0/0 | 3/0/0/0 | 3/3 → 3/3 | needs_clarification → needs_clarification | False → False | True → True |
| stable | exp-23 | 2/0/1/0 | 2/0/1/0 | 3/3 → 3/3 | needs_clarification → needs_clarification | False → False | True → True |
| stable | exp-28 | 3/1/1/0 | 3/1/1/0 | 4/4 → 4/4 | parsed → parsed | True → True | False → False |
| stable | exp-29 | 3/1/2/0 | 1/1/4/1 | 4/4 → 3/3 | needs_clarification → needs_clarification | False → False | True → True |
| stable | exp-30 | 3/1/1/0 | 2/1/2/0 | 4/4 → 3/3 | parsed → needs_clarification | True → False | False → True |



Переходы допуска для stable: нет решения → False: 1, False → False: 4, True → True: 4, True → False: 1.

| testing | exp-02 | invalid_json_or_envelope | 4/0/1/0 | н/д → 4/4 | нет решения → needs_clarification | нет решения → False | нет решения → True |
| testing | exp-04 | invalid_json_or_envelope | invalid_json_or_envelope | н/д → н/д | нет решения → нет решения | нет решения → нет решения | нет решения → нет решения |
| testing | exp-06 | 3/1/0/0 | invalid_json_or_envelope | 4/4 → н/д | parsed → нет решения | True → нет решения | False → нет решения |
| testing | exp-09 | invalid_json_or_envelope | 2/1/0/0 | н/д → 4/4 | нет решения → parsed | нет решения → True | нет решения → False |
| testing | exp-10 | invalid_json_or_envelope | invalid_json_or_envelope | н/д → н/д | нет решения → нет решения | нет решения → нет решения | нет решения → нет решения |
| testing | exp-18 | 3/0/0/1 | invalid_json_or_envelope | 4/4 → н/д | needs_clarification → нет решения | False → нет решения | True → нет решения |
| testing | exp-23 | 3/0/0/0 | 3/0/0/0 | 3/3 → 3/3 | needs_clarification → needs_clarification | False → False | True → True |
| testing | exp-28 | invalid_json_or_envelope | invalid_json_or_envelope | н/д → н/д | нет решения → нет решения | нет решения → нет решения | нет решения → нет решения |
| testing | exp-29 | invalid_json_or_envelope | 5/1/0/0 | н/д → 7/7 | нет решения → parsed | нет решения → True | нет решения → False |
| testing | exp-30 | 4/1/0/0 | invalid_json_or_envelope | 5/5 → н/д | parsed → нет решения | True → нет решения | False → нет решения |



Переходы допуска для testing: нет решения → False: 1, нет решения → нет решения: 3, True → нет решения: 2, нет решения → True: 2, False → нет решения: 1, False → False: 1.

## Потерянные бизнес-факты и фактические ответы

| ID | Поле | Модель | До очистки (исход факта) | После очистки (исход факта) | Допуск до / после |
|---|---|---|---|---|---|
| exp-02 | city | gigachat | missing_fact | missing_fact | н/д / н/д |
| exp-02 | city | stable | missing_fact | missing_fact | н/д / False |
| exp-02 | city | testing | no_response | missing_fact | н/д / False |
| exp-04 | vehicle_brand | gigachat | missing_fact | missing_fact | н/д / н/д |
| exp-04 | vehicle_brand | stable | missing_fact | missing_fact | False / False |
| exp-04 | vehicle_brand | testing | no_response | no_response | н/д / н/д |
| exp-04 | vehicle_model | gigachat | missing_fact | missing_fact | н/д / н/д |
| exp-04 | vehicle_model | stable | missing_fact | missing_fact | False / False |
| exp-04 | vehicle_model | testing | no_response | no_response | н/д / н/д |
| exp-04 | vehicle_year | gigachat | correct_fact | missing_fact | н/д / н/д |
| exp-04 | vehicle_year | stable | correct_fact | missing_fact | False / False |
| exp-04 | vehicle_year | testing | no_response | no_response | н/д / н/д |
| exp-30 | city | gigachat | missing_fact | missing_fact | False / False |
| exp-30 | city | stable | missing_fact | missing_fact | True / False |
| exp-30 | city | testing | correct_fact | no_response | True / н/д |
| exp-30 | execution_conditions.wheels_locked | gigachat | correct_fact | missing_fact | False / False |
| exp-30 | execution_conditions.wheels_locked | stable | correct_fact | missing_fact | True / False |
| exp-30 | execution_conditions.wheels_locked | testing | correct_fact | no_response | True / н/д |

## Вывод о гипотезе

- gigachat: снижение сквозной полноты (-8.51 п.п.), изменение условного F1 в общей подвыборке -4.7 п.п.

- stable: снижение сквозной полноты (-6.38 п.п.), изменение условного F1 в общей подвыборке -4.05 п.п.

- testing: рост сквозной полноты (2.13 п.п.), изменение условного F1 в общей подвыборке 0.0 п.п.

На корпусе локально подтверждена потеря эталонной цитаты exp-02 (город), exp-04 (характеристики автомобиля), exp-30 (город и колёса). Однако изменение качества зависит от конкретной модели и валидности ответа. Один ответ на вариант и десять пар не обеспечивают статистически устойчивого причинного вывода, поэтому результат относится только к исследованным примерам.
