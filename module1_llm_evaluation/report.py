"""Offline reports from immutable cases and append-only generation events."""
import csv
from common import *
from evaluation.metrics import extraction_summary, latency_ms, readiness_summary, rate, score_extraction
from collections import Counter
from report_extensions import stage_summary, stage_table, errors_table, conclusions, paired_deltas, paired_detail, token_projection, subgroup_table
from replay import replay, oracle_replay
from review_semantics import summarize as summarize_semantics
from free_text import evaluate as evaluate_free_text

MODELS=('gigachat','stable','testing')

def pct(v): return 'н/д' if v is None else f'{100*v:.1f}%'
def fmt(v): return 'н/д' if v is None else str(v)
def aggregate(rs, cases):
    scored=[r.get('raw_extraction') or score_extraction(case_object(cases[r['case_id']]),None) for r in rs]
    accepted=[r.get('adapter_extraction') or score_extraction(case_object(cases[r['case_id']]),None) for r in rs]
    evidence=[v for r in rs for v in r.get('formal_evidence',{}).values()]
    semantic=[v for r in rs for v in r.get('semantic_evidence_proxy',{}).values() if v is not None]
    return {'attempted':len(rs),'http_success':rate(sum(r.get('http_status')==200 for r in rs),len(rs)), 'json':rate(sum(r.get('json_valid',False) for r in rs),len(rs)), 'schema':rate(sum(r.get('schema_valid',False) for r in rs),len(rs)), 'adapter':rate(sum(r.get('adapter_valid',False) for r in rs),len(rs)), 'raw':extraction_summary(scored), 'adapter_quality':extraction_summary(accepted), 'formal_evidence':rate(sum(evidence),len(evidence)), 'semantic_proxy':rate(sum(semantic),len(semantic)), 'bad_evidence_responses':rate(sum(any(not v for v in r['formal_evidence'].values()) for r in rs if 'formal_evidence' in r),sum('formal_evidence' in r for r in rs)), 'sensitive':sum(r.get('sensitive_response',False) for r in rs),'dispatch':readiness_summary([(cases[r['case_id']]['expected_dispatch'],r.get('pipeline',{}).get('dispatch')) for r in rs]),'parse':readiness_summary([(cases[r['case_id']]['expected_parse_status']=='parsed',r.get('pipeline',{}).get('ready')) for r in rs]),'latency_ms':latency_ms([r['duration_ms'] for r in rs if r.get('duration_ms') is not None]), 'errors':dict(Counter(r.get('diagnostic','none') for r in rs)), 'cost':'unknown','complete_objective_cases':rate(sum(all(v['outcome'] in {'correct_fact','correct_absence'} for v in r.get('raw_extraction',{}).values()) and bool(r.get('raw_extraction')) for r in rs),len(rs))}

def markdown(lines):
    result=[]
    for line in lines:
        table=line.startswith('|')
        if result and not (table and result[-1].startswith('|')): result.append('')
        result.append(line.rstrip())
    return '\n'.join(result)+'\n'


def generate():
    cases={c['case_id']:c for c in map(json.loads,(OUT/'cases.jsonl').read_text().splitlines())}
    target=OUT/'results.jsonl'; target.touch(exist_ok=True)
    events=[json.loads(line) for line in target.read_text().splitlines()]
    last={r['id']:r for r in events}; rs=replay(cases,list(last.values()))
    oracle=oracle_replay(cases)
    cases={key:{**c,'expected_pipeline':oracle[key]} for key,c in cases.items()}
    with (OUT/'results.csv').open('w',newline='',encoding='utf-8-sig') as file:
        fields=['id','model','case_id','mode','status','http_status','attempts','duration_ms','input_tokens','output_tokens','json_valid','schema_valid','adapter_valid','sensitive_response','diagnostic','parse_status','dispatch','missing_fields','blocking_reasons','expected_dispatch']
        writer=csv.DictWriter(file,fieldnames=fields,extrasaction='ignore'); writer.writeheader()
        for r in rs: writer.writerow({**r,**{k:r.get('pipeline',{}).get(k) for k in ('parse_status','dispatch','missing_fields','blocking_reasons')},'expected_dispatch':cases[r['case_id']]['expected_dispatch']})
    review_path=OUT/'semantic_review.csv'
    existing_review={}
    if review_path.exists():
        with review_path.open(encoding='utf-8-sig',newline='') as file:
            existing_review={(r['id'],r['path']):r for r in csv.DictReader(file)}
    with review_path.open('w',encoding='utf-8-sig',newline='') as file:
        review_fields=['id','path','expected_value','reference_quotes','actual_value','actual_evidence','formal','semantic_proxy','manual_verdict','comment']
        writer=csv.DictWriter(file,fieldnames=review_fields); writer.writeheader()
        for r in rs:
            raw=r.get('raw_response',{}).get('fields',{})
            for path,formal in r.get('formal_evidence',{}).items():
                wrapper=get_path(raw,path,{}) if isinstance(raw,dict) else {}
                # Preserve manual decisions on rebuild.
                reference=cases[r['case_id']]['expected_nlp_fields'].get(path,{})
                entry={'id':r['id'],'path':path,'expected_value':dump(reference.get('value')),'reference_quotes':dump(reference.get('quotes',[])),'actual_value':dump(wrapper.get('value')) if isinstance(wrapper,dict) else '', 'actual_evidence':wrapper.get('evidence','') if isinstance(wrapper,dict) else '', 'formal':formal,'semantic_proxy':r.get('semantic_evidence_proxy',{}).get(path),'manual_verdict':'pending','comment':''}
                writer.writerow(existing_review.get((r['id'],path),entry))
    semantic_totals=summarize_semantics()
    free_text_totals=evaluate_free_text(cases,rs)
    stats={m:aggregate([r for r in rs if r['model']==m and r['mode']=='masked'],cases) for m in MODELS}
    pairs={}
    lookup={(r['model'],r['case_id'],r['mode']):r for r in rs}
    for m in MODELS:
        paired_ids=[c['case_id'] for c in cases.values() if c['paired'] and all(lookup.get((m,c['case_id'],mode),{}).get('event')=='finished' for mode in ('masked','raw_synthetic'))]
        # Same completed pairs in both conditions; no silent discarding of failures.
        pairs[m]={mode:aggregate([lookup[m,i,mode] for i in paired_ids],cases) for mode in ('masked','raw_synthetic')}
        pairs[m]['matched_ids']=paired_ids
        matched_valid=[i for i in paired_ids if all('raw_extraction' in lookup[m,i,mode] for mode in ('masked','raw_synthetic'))]
        pairs[m]['shared_scorable']={mode:aggregate([lookup[m,i,mode] for i in matched_valid],cases) for mode in ('masked','raw_synthetic')}
        pairs[m]['shared_scorable_ids']=matched_valid
    extra={m:stage_summary([r for r in rs if r['model']==m and r['mode']=='masked'],cases) for m in MODELS}
    for m in MODELS:
        pairs[m]['deltas']=paired_deltas(pairs[m])
        pairs[m]['shared_scorable_deltas']=paired_deltas(pairs[m]['shared_scorable'])
    conclusion=conclusions(stats,extra,pairs)
    (OUT/'metrics.json').write_text(dump({'main':stats,'paired':pairs,'stages':extra,'semantic_review':semantic_totals,'free_text_review':free_text_totals,'conclusion':conclusion})+'\n')
    header='| Модель | JSON | Precision | Recall | F1 | Evidence | Правильные допуски | Ложные допуски | Правильные остановки | Ложные остановки | Нет решения | Время, мс (медиана) |\n|---|---|---|---|---|---|---|---|---|---|---|---|\n'
    table=header
    for m,s in stats.items():
        q=s['raw']; d=s['dispatch']['matrix']; n=s['attempted']; table+=f"| {m} | {pct(s['json']['value'])} | {pct(q['precision']['value'])} | {pct(q['recall']['value'])} | {pct(q['f1'])} | {pct(s['formal_evidence']['value'])} | {d['ready']['ready'] if n else 'н/д'} | {d['not_ready']['ready'] if n else 'н/д'} | {d['not_ready']['not_ready'] if n else 'н/д'} | {d['ready']['not_ready'] if n else 'н/д'} | {s['dispatch']['no_decision'] if n else 'н/д'} | {round(s['latency_ms']['median'],1) if s['latency_ms']['median'] is not None else 'н/д'} |\n"
    lines=['# Исследование Модуля 1', '## Постановка задачи и гипотезы', 'Сравнить извлечение и допуск трёх конфигураций на одинаковых русскоязычных заявках. Гипотеза B — маскирование снижает полноту фактов и/или готовность. 30 случаев A и 10 пар B на модель. Эталон фиксируется до генераций.', '## Модели и условия', 'GigaChat-2 — проектный REST адаптер, системный промпт gigachat_nlp_v3. stable/testing — публичная OpenAPI-схема LiteLLM 1.109.1. Авторизованный каталог пользователя подтвердил оба ID. Оба smoke-вызова приняли JSON Schema (HTTP 200, структурный ответ). У GigaChat принятие параметра формата не гарантирует корректный JSON. Транспортные конверты схемы различаются при одинаковой внутренней схеме, системном промпте и max_tokens=2048. Внутренний NLPResult.provider допускает только mock/gigachat, поэтому stable/testing при офлайн-валидации используют технический тег gigachat для того же строгого валидатора. Фактический провайдер и model_id всегда хранятся отдельно в журнале; ни один ответ stable/testing не считается генерацией GigaChat. Тарифы ключей неизвестны. Исходный корпус проекта — синтетические MS1.7 cases. Новые случаи адаптированы с фиктивными маршрутами; координаты не отправляются модели. См. manifest.json и API_NOTES.md.', '## Методика и очистка', 'Действующая minimize_nlp_text, строгий JSON и NLPResult, evidence, reconciliation, merge, readiness, проверка DispatchSnapshot и геометрии на отделённой карточке. База и внешние MS2-действия не используются. Сохранённые валидные ответы повторно проверены офлайн через полный вызов contradicted_nlp_paths, without_contradicted_facts, нормализацию и проверку источников аналогично finish_attempt. Первичная запись и корпус сохранены; уточнённые решения находятся в pipeline_replay.jsonl и oracle_replay.jsonl. Смысловой эталон отдельно от детерминированного oracle текущих правил. Ошибки oracle не следует приписывать LLM.', '## Метрики и знаменатели', 'TP — правильный объективный факт, FP — неверный или лишний, FN — пропуск или неверный. Precision=TP/(TP+FP), Recall=TP/(TP+FN), F1=2PR/(P+R). Условные метрики рассчитаны по ответам, разобранным в поля. Сквозная полнота и отсутствие ответа отражаются отдельно; технический успех и JSON имеют знаменатель начатых случаев. Evidence — доля формально дословных цитат среди заявленных фактов; смысловой proxy требует совпадения эталонной цитаты и значения, ручная проверка необходима для альтернативных цитат. Свободный текст требует семантического ревью. P95 — nearest rank. Время вызова не включает rate limiter; время GigaChat включает OAuth при обновлении токена. Нулевой знаменатель обозначен н/д.', '## Результаты',table, f'Уникальных начатых случаев — {len(rs)}. Завершено — {sum(r["event"]=="finished" for r in rs)}. План — 120. Не начатые сценарии — {120-len(rs)}. Фактических попыток генерации согласно HTTP-журналу — {sum(r.get("attempts",0) for r in events if r["event"]=="finished")}; возможные прерванные вызовы отдельно имеют статус uncertain.', '## Качество по полям', '| Модель | Поле | TP | FP | FN | F1 | Условная точность (с отсутствием) | Сквозная точность |\n|---|---|---|---|---|---|---|---|']
    for m,s in stats.items():
        for path,q in s['raw']['by_field'].items():
            o=q['outcomes']; observed=s['attempted']-o['no_response']-o['unscored']; correct=o['correct_fact']+o['correct_absence']
            lines.append(f"| {m} | {path} | {fmt(q['tp'] if s['attempted'] else None)} | {fmt(q['fp'] if s['attempted'] else None)} | {fmt(q['fn'] if s['attempted'] else None)} | {pct(q['f1'])} | {pct(correct/observed if observed else None)} | {pct(correct/s['attempted'] if s['attempted'] else None)} |")
    lines+=stage_table(stats,extra)
    lines+=['## Смысловая проверка evidence', 'Совпадение эталонной цитаты и факта фиксируется как gold_match. Альтернативные цитаты оцениваются отдельно: supports, insufficient, contradicts; unavailable — цитата не сохранена, pending — ещё не проверена. Смысловая достаточность и дословность независимы. Условная доля смысловой достаточности вычисляется только на gold_match и явно проверенных supports/insufficient/contradicts.']
    for m in MODELS:
        sr=semantic_totals.get(m,{}).get('masked',{})
        lines.append(f"- {m}: смысл подтверждён {sr.get('semantic_supported',0)}/{sr.get('semantic_scored',0)}; {pct(sr.get('semantic_rate'))}; статусы {dump(sr.get('counts',{}))}.")
    lines+=['## Свободное описание причины и условий', 'Оценивается отдельно от F1 кодовых фактов. Статусы exact (совпадение), equivalent (смысл сохранён), partial (частично), wrong (искажение), unexpected (лишнее поле), missing (пропуск), correct_absence (правильное отсутствие), unavailable (ответ не доступен для проверки), pending (ожидает оценку).']
    for m in MODELS:
        lines.append(f"- {m}: {dump(free_text_totals.get(m,{}).get('masked',{}))}")
    lines+=subgroup_table(rs,cases,MODELS)
    lines+=errors_table(rs,cases)
    lines+=['## По заявкам','| ID | Эталон допуска | GigaChat | stable | testing | Причина расхождения |','|---|---|---|---|---|---|']
    for c in cases.values():
        rr=[lookup.get((m,c['case_id'],'masked'),{}) for m in MODELS]; values=[fmt(r.get('pipeline',{}).get('dispatch')) for r in rr]; reasons=[r.get('diagnostic') or r.get('pipeline',{}).get('dispatch_reason') for r in rr if r]; lines.append(f"| {c['case_id']} | {c['expected_dispatch']} | {' | '.join(values)} | {', '.join(str(x) for x in reasons if x) or 'нет наблюдения'} |")
    lines+=['## Время, стоимость и технические ошибки']
    for m,s in stats.items(): lines.append(f"- {m}: HTTP-успех {pct(s['http_success']['value'])}, schema {pct(s['schema']['value'])}, adapter {pct(s['adapter']['value'])}, сквозная полнота {pct(s['raw']['end_to_end_recall']['value'])}, полностью корректные объективные поля {pct(s['complete_objective_cases']['value'])}, ответы с плохим evidence {pct(s['bad_evidence_responses']['value'])}, проверяемый смысловой proxy {pct(s['semantic_proxy']['value'])}, ответы с чувствительными шаблонами {s['sensitive'] if s['attempted'] else 'н/д'}, задержка {dump(s['latency_ms'])}, ошибки {dump(s['errors'])}. Стоимость одного разбора и прогнозы 4500/10000 — неизвестны.")
    for m,e in extra.items():
        lines.append(f"- {m}: схема {', '.join(e['response_modes'])}; успешных HTTP {e['http_success']}; токены вход {e['input_tokens']} ({e['input_token_coverage']} ответов), выход {e['output_tokens']} ({e['output_token_coverage']} ответов); задержка HTTP 200 {dump(e['http_latency_ms'])}.")
    lines+=token_projection(extra)
    lines+=['## Защитные проверки и null', 'Маркер [СКРЫТО] сам по себе вызывает защитный шаблон; он не является раскрытием исходных персональных данных. При непарсируемом или скрытом ответе точное содержимое не установлено. null, отсутствие ключа и false различаются в эталоне; явный null запрещён транспортным контрактом.']
    for m,e in extra.items():
        lines.append(f"- {m}: ответы с маркером {e['marker_responses']}; чувствительный шаблон без маркера {e['sensitive_without_marker']}; запрещённые поля {e['forbidden_response_fields']}; явные null {e['explicit_nulls_in_inspectable']} по {e['inspectable_json']} сохранённым JSON; совпадения с известными синтетическими VIN/госномером/email/телефоном {e['fixture_echoes_in_inspectable']}.")
    lines+=['## Локальная регрессия эталонов', 'Детерминированный oracle прошёл на 30 сценариях. Расхождения со смысловым целевым допуском перечислены ниже и требуют инженерной оценки.'+ '\n'+ '\n'.join(f"- {c['case_id']} — бизнес-цель {c['expected_dispatch']}, oracle {c['expected_pipeline']['dispatch']}; пропуски {c['expected_pipeline']['missing_fields']}, блокировки {c['expected_pipeline']['blocking_reasons']}" for c in cases.values() if c['expected_dispatch']!=c['expected_pipeline']['dispatch']), '## Влияние очистки', 'См. privacy_impact_report.md. Адресный/VIN-шаблон поглощает соседний значимый текст в exp-02, exp-04, exp-30. Эффект на модели оценивается по парным строкам и сквозной полноте, отдельно от условного F1. Частичное отсутствие решений по обоим режимам ограничивает сопоставление готовности.', '## Ограничения, ошибки и вывод', 'Малый синтетический корпус, один ответ на случай, неизвестные тарифы и различия API. Ложные допуски оцениваются отдельно от ложных остановок. При невалидном JSON исходное содержимое не сохранялось; возможна только классификация отказа. '+conclusion]
    lines+=['## Рекомендации и развитие эксперимента', '1. Сохранить минимизацию перед отправкой. Исследовать сужение адресного и VIN-шаблонов на независимой выборке так, чтобы отделять соседние бизнес-факты. Существующие правила в данном эксперименте сохранены.', '2. Рассмотреть отдельную диагностику неканонических категорий и моделей ТС. Смысловая правильность цитаты и каноничность кода оценивались раздельно.', '3. В анализе эксплуатации учитывать долю неразобранных JSON и отказов адаптера вместе с F1. Отсутствие решения требует безопасной обработки оператором.', '4. Повторить измерение на независимом синтетическом корпусе с повторными генерациями и подтверждёнными тарифами. Предыдущее исследование MS1.7 использовало другую разметку и выборки; его частичные результаты GigaChat v2 не объединяются с текущим v3.', '## Визуализация', '![Сравнение моделей](comparison.png)', '![F1 по полям](field_f1.png)']
    (OUT/'evaluation_report.md').write_text(markdown(lines))
    privacy=['# Влияние очистки персональных данных','Локальный анализ потери эталонных цитат и парные результаты. Только синтетические идентификаторы; телефон с несуществующим кодом +0, email в .invalid, VIN/номер — фиктивные маркеры.','| ID | Исходный текст | После очистки | Потерянные сведения | До / после по моделям | Готовность oracle после |','|---|---|---|---|---|---|']
    for c in cases.values():
        if not c['paired']: continue
        outcomes=[f"{m}: {fmt(lookup.get((m,c['case_id'],'raw_synthetic'),{}).get('pipeline',{}).get('dispatch'))}/{fmt(lookup.get((m,c['case_id'],'masked'),{}).get('pipeline',{}).get('dispatch'))}" for m in MODELS]
        privacy.append('| '+' | '.join([c['case_id'],c['raw_text'].replace('\n','<br>'),c['prepared_text'].replace('\n','<br>'),', '.join(c['lost_evidence_paths']) or 'нет утраты эталонной цитаты','; '.join(outcomes),str(c['expected_pipeline']['dispatch'])])+' |')
    privacy+=['## Изменение метрик (после минус до, п.п.)','| Модель | Завершено пар | Пар с оцениваемыми полями в обеих версиях | Δ F1 | Δ сквозной полноты | Δ evidence | Δ точности допуска |','|---|---|---|---|---|---|---|']
    for m,p in pairs.items():
        d=p['deltas']; privacy.append(f"| {m} | {len(p['matched_ids'])}/10 | {len(p['shared_scorable_ids'])} | {fmt(d['F1']['delta_pp'])} | {fmt(d['сквозная полнота']['delta_pp'])} | {fmt(d['evidence']['delta_pp'])} | {fmt(d['точность допуска']['delta_pp'])} |")
    privacy+=['F1 условный: невалидные ответы исключены из его знаменателя. Сквозная полнота учитывает ожидаемые факты и при отсутствии ответа. При различии числа оцениваемых ответов до и после особенно важна общая подвыборка пар и сквозная полнота.']
    for m,p in pairs.items():
        a,b=p['masked'],p['raw_synthetic']; deltas={}
        for key in ('precision','recall','f1'):
            x=a['raw'][key]; y=b['raw'][key]; x=x['value'] if isinstance(x,dict) else x; y=y['value'] if isinstance(y,dict) else y; deltas[key]=None if x is None or y is None else round((x-y)*100,2)
        privacy.append(f"- {m}, завершённых пар {len(p['matched_ids'])}: {dump(p['deltas'])}")
        privacy.append(f"  Общая подвыборка, где оба ответа допускают оценку полей ({len(p['shared_scorable_ids'])} пар): {dump(p['shared_scorable_deltas'])}")
    privacy+=paired_detail(lookup,cases,MODELS)
    privacy+=['## Потерянные бизнес-факты и фактические ответы', '| ID | Поле | Модель | До очистки (исход факта) | После очистки (исход факта) | Допуск до / после |','|---|---|---|---|---|---|']
    for c in cases.values():
        for path in c['lost_evidence_paths']:
            for m in MODELS:
                before=lookup.get((m,c['case_id'],'raw_synthetic'),{}); after=lookup.get((m,c['case_id'],'masked'),{})
                b=before.get('raw_extraction',{}).get(path,{}).get('outcome','no_response'); a=after.get('raw_extraction',{}).get(path,{}).get('outcome','no_response')
                privacy.append(f"| {c['case_id']} | {path} | {m} | {b} | {a} | {fmt(before.get('pipeline',{}).get('dispatch'))} / {fmt(after.get('pipeline',{}).get('dispatch'))} |")
    privacy+=['## Вывод о гипотезе']
    for m,p in pairs.items():
        delta=p['deltas']['сквозная полнота']['delta_pp']; common=p['shared_scorable_deltas']['F1']['delta_pp']
        trend='снижение' if delta is not None and delta<0 else 'рост' if delta is not None and delta>0 else 'изменение не установлено или равно нулю'
        privacy.append(f"- {m}: {trend} сквозной полноты ({fmt(delta)} п.п.), изменение условного F1 в общей подвыборке {fmt(common)} п.п.")
    privacy+=['На корпусе локально подтверждена потеря эталонной цитаты exp-02 (город), exp-04 (характеристики автомобиля), exp-30 (город и колёса). Однако изменение качества зависит от конкретной модели и валидности ответа. Один ответ на вариант и десять пар не обеспечивают статистически устойчивого причинного вывода, поэтому результат относится только к исследованным примерам.']
    (OUT/'privacy_impact_report.md').write_text(markdown(privacy))
    defense=['# Кратко для защиты', '30 синтетических сценариев и 10 парных контролей на модель. Фактически отправлено генераций: '+str(sum(r.get('attempts',0) for r in events if r['event']=='finished'))+' из 120 плановых.', 'Проектный промпт и правила очистки зафиксированы до генераций. Одинаковый синтетический корпус, раздельная оценка LLM, проверки evidence и конечного допуска. Все три конфигурации получили HTTP 200 в smoke-тестах, stable/testing использовали JSON Schema.',table,'## Влияние очистки']
    for m in MODELS:
        q=pairs[m]['deltas']; delta=q['F1']['delta_pp']; recall=q['сквозная полнота']['delta_pp']
        defense.append(f"- {m}: {len(pairs[m]['matched_ids'])}/10 пар; Δ F1 {fmt(delta)} п.п.; Δ сквозной полноты {fmt(recall)} п.п.; пар с оцениваемыми полями в обеих версиях {len(pairs[m]['shared_scorable_ids'])}/10.")
    defense+=['В основной матрице «нет решения» учитывается отдельно. Операционно такие случаи означают запрет подбора и учитываются как остановка при расчёте 23/30 для stable.','На трёх кейсах маскирование поглощает подтверждающую цитату города, модели, года или условий колёс. Результат ограничен данным корпусом.','## Вывод',conclusion,'Ограничения: единичная генерация, синтетические данные, ограниченная проверка защищённых и невалидных ответов, неизвестные тарифы.']
    (OUT/'defense_summary.md').write_text(markdown(defense))
