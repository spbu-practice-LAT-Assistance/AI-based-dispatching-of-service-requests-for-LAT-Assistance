"""Additional reproducible summaries for the final experiment."""
from collections import Counter
from evaluation.metrics import rate, readiness_summary, latency_ms
from common import dump, get_path


def fraction(num, den):
    return 'н/д' if not den else f'{num}/{den} ({num / den:.1%})'


def stage_summary(rows, cases):
    completed = [r for r in rows if r.get('event') == 'finished']
    successful = [r for r in completed if r.get('http_status') == 200]
    decisions = [r for r in completed if 'pipeline' in r]
    actual = readiness_summary([(cases[r['case_id']]['expected_dispatch'], bool(r.get('pipeline', {}).get('dispatch'))) for r in completed])
    # Clarification is an explicit parse status; route geometry may also require input.
    clarify = readiness_summary([(cases[r['case_id']]['expected_clarification'],
        r['pipeline']['parse_status'] == 'needs_clarification' or r['pipeline'].get('dispatch_reason') == 'route_geometry_required' if 'pipeline' in r else None) for r in rows])
    checks = Counter()
    for r in decisions:
        expected = cases[r['case_id']]['expected_pipeline']
        p = r['pipeline']
        checks['missing_match'] += set(p['missing_fields']) == set(expected['missing_fields'])
        checks['normalized_card_match'] += p.get('normalized_card') == expected.get('normalized_card')
        checks['blockers_match'] += {(b['code'],tuple(b['paths'])) for b in p['blocking_reasons']} == {(b['code'],tuple(b['paths'])) for b in expected['blocking_reasons']}
    inspectable=[r for r in completed if isinstance(r.get('raw_response'),dict)]
    explicit_nulls=0
    fixture_echoes=0
    for r in inspectable:
        content=dump(r['raw_response']).casefold()
        fixture_echoes+=any(token.casefold() in content for token in ('SYNTHETIC-VIN-VOID','TEST-PLATE-VOID','fixture@example.invalid','dispatch-fixture@example.invalid','+0 (000) 000-00-00'))
        fields=r['raw_response'].get('fields',{})
        if isinstance(fields,dict):
            flat={k:v for k,v in fields.items() if k!='execution_conditions'}
            if isinstance(fields.get('execution_conditions'),dict): flat.update({'execution_conditions.'+k:v for k,v in fields['execution_conditions'].items()})
            explicit_nulls+=sum(v is None or isinstance(v,dict) and 'value' in v and v['value'] is None for v in flat.values())
    return {'fixture_echoes_in_inspectable':fixture_echoes,'inspectable_json':len(inspectable),'explicit_nulls_in_inspectable':explicit_nulls,'marker_responses':sum(r.get('contains_redaction_marker',False) for r in completed),'sensitive_without_marker':sum(r.get('sensitive_response',False) and not r.get('contains_redaction_marker',False) for r in completed),'forbidden_response_fields':sum(bool(r.get('forbidden_response_fields')) for r in completed),'completed':len(completed),'http_success':len(successful),'decisions':len(decisions),
        'operational_dispatch':actual,'clarification':clarify,'oracle_comparison':dict(checks),
        'http_latency_ms':latency_ms([r['duration_ms'] for r in successful]),
        'input_tokens':sum(r['input_tokens'] for r in successful if isinstance(r.get('input_tokens'),int)),
        'output_tokens':sum(r['output_tokens'] for r in successful if isinstance(r.get('output_tokens'),int)),
        'input_token_coverage':sum(isinstance(r.get('input_tokens'),int) for r in successful),
        'output_token_coverage':sum(isinstance(r.get('output_tokens'),int) for r in successful),
        'response_modes':sorted({r['response_mode'] for r in rows if r.get('response_mode')})}


def errors_table(rows, cases):
    lines=['## Ошибки и расхождения по этапам',
           '| Модель | ID | Ошибочные факты | Пропуски | Лишние факты | Ошибка/причина остановки |',
           '|---|---|---|---|---|---|']
    for r in rows:
        if r.get('mode') != 'masked': continue
        extraction=r.get('raw_extraction',{}); p=r.get('pipeline',{})
        paths=lambda kind: ', '.join(k for k,v in extraction.items() if v['outcome']==kind) or '—'
        reason = r.get('diagnostic') or p.get('dispatch_reason') or '—'
        if not extraction or reason != '—' or any(v['outcome'] not in {'correct_fact','correct_absence'} for v in extraction.values()):
            lines.append(f"| {r['model']} | {r['case_id']} | {paths('wrong_value')} | {paths('missing_fact')} | {paths('unexpected_fact')} | {reason} |")
    return lines


def stage_table(stats, extra):
    lines=['## Раздельная оценка исходного ответа, адаптера и пайплайна',
           '| Модель | Разобрано фактов (ответов) | F1 LLM | F1 после адаптера | Сквозная полнота после адаптера | Решений parse | Нет решения | Допуск (операционный) TP / FP / TN / FN | Уточнение TP / FP / TN / FN / нет решения | Причины совпали с oracle |',
           '|---|---|---|---|---|---|---|---|---|---|']
    val=lambda x:'н/д' if x is None else f'{x:.1%}'
    for model,s in stats.items():
        e=extra[model]; d=e['operational_dispatch']['matrix']; c=e['clarification']['matrix']; q=s['raw']; a=s['adapter_quality']
        lines.append(f"| {model} | {s['attempted']-q['outcomes']['no_response']//len(q['by_field'])} | {val(q['f1'])} | {val(a['f1'])} | {val(a['end_to_end_recall']['value'])} | {e['decisions']} | {s['dispatch']['no_decision']} | {d['ready']['ready']} / {d['not_ready']['ready']} / {d['not_ready']['not_ready']} / {d['ready']['not_ready']} | {c['ready']['ready']} / {c['not_ready']['ready']} / {c['not_ready']['not_ready']} / {c['ready']['not_ready']} / {e['clarification']['no_decision']} | {fraction(e['oracle_comparison'].get('blockers_match',0),e['decisions'])} |")
    lines.append('Операционный допуск считает завершённый технический отказ остановкой подбора. В основной матрице такие ответы отражены как «нет решения». Уточнение считается явным при needs_clarification либо недостающей геометрии маршрута; ошибка обработки учитывается отдельно.')
    return lines


def conclusions(stats, extra, pairs):
    finished=all(s['attempted']==30 and extra[m]['completed']==30 and len(pairs[m]['matched_ids'])==10 for m,s in stats.items())
    if not finished:
        return 'Измерение ещё не завершено. Приведены только фактические наблюдения, итоговый рейтинг будет рассчитан после завершения всех пар.'
    candidates=[m for m,s in stats.items() if s['raw']['f1'] is not None]
    f1=max(candidates,key=lambda m: stats[m]['raw']['f1']) if candidates else None
    # Safety first, then correct operating decisions, adapter recall and latency.
    ranked=sorted(stats,key=lambda m:(extra[m]['operational_dispatch']['false_ready'], -extra[m]['operational_dispatch']['accuracy']['value'], -(stats[m]['adapter_quality']['end_to_end_recall']['value'] or 0), extra[m]['http_latency_ms']['median'] or float('inf')))
    lead=ranked[0]
    return (f'По условному F1 объективных фактов лидирует {f1 or "н/д"}. '
            f'Для действующего пайплайна по критерию минимизации ложных допусков, затем максимизации правильных операционных решений, полноты после адаптера и задержки первой стоит {lead}. '
            f'У неё ложных допусков {extra[lead]["operational_dispatch"]["false_ready"]}, правильных операционных решений {extra[lead]["operational_dispatch"]["accuracy"]["numerator"]}/30. '
            'Это сравнительный результат заданного корпуса и приоритетов. Стоимость и устойчивость требуют дополнительных данных.')


def paired_deltas(pair):
    a,b=pair['masked'],pair['raw_synthetic']
    vals={}
    for label, fn in {
        'Precision':lambda x:x['raw']['precision']['value'], 'Recall':lambda x:x['raw']['recall']['value'],
        'F1':lambda x:x['raw']['f1'], 'сквозная полнота':lambda x:x['raw']['end_to_end_recall']['value'],
        'полнота адаптера':lambda x:x['adapter_quality']['end_to_end_recall']['value'],
        'JSON':lambda x:x['json']['value'], 'evidence':lambda x:x['formal_evidence']['value'],
        'точность допуска':lambda x:x['dispatch']['accuracy']['value'],
        'получено решение допуска':lambda x:(1-x['dispatch']['no_decision_rate']['value']) if x['dispatch']['no_decision_rate']['value'] is not None else None}.items():
        x,y=fn(a),fn(b); vals[label]={'before':y,'after':x,'delta_pp':None if x is None or y is None else round((x-y)*100,2)}
    return vals


def paired_detail(lookup, cases, models):
    lines=['## Сопоставление каждой пары и причин расхождения',
           '| Модель | ID | Факты до (TP/ошибка/пропуск/лишний) | Факты после | Дословное evidence до/после | Parse до/после | Допуск до/после | Уточнение до/после |',
           '|---|---|---|---|---|---|---|---|']
    def counts(row):
        if 'raw_extraction' not in row: return row.get('diagnostic','н/д')
        c=Counter(v['outcome'] for v in row['raw_extraction'].values())
        return '/'.join(str(c[k]) for k in ('correct_fact','wrong_value','missing_fact','unexpected_fact'))
    def evidence(row):
        values=list(row.get('formal_evidence',{}).values()); return f'{sum(values)}/{len(values)}' if values else 'н/д'
    def value(row,key):
        if 'pipeline' not in row: return 'нет решения'
        return str(row['pipeline'].get(key))
    for model in models:
        transitions=Counter()
        for case in cases.values():
            if not case['paired']: continue
            before=lookup.get((model,case['case_id'],'raw_synthetic'),{})
            after=lookup.get((model,case['case_id'],'masked'),{})
            lines.append(f"| {model} | {case['case_id']} | {counts(before)} | {counts(after)} | {evidence(before)} → {evidence(after)} | {value(before,'parse_status')} → {value(after,'parse_status')} | {value(before,'dispatch')} → {value(after,'dispatch')} | {value(before,'clarification')} → {value(after,'clarification')} |")
            if before.get('event')=='finished' and after.get('event')=='finished':
                transitions[(value(before,'dispatch'),value(after,'dispatch'))]+=1
        lines.append('')
        lines.append(f"Переходы допуска для {model}: "+(', '.join(f'{a} → {b}: {n}' for (a,b),n in transitions.items()) or 'нет завершённых пар')+'.')
    return lines


def token_projection(extra):
    lines=['## Прогноз затрат и токенов',
           'При известных ставках цена одного разбора равна среднему числу входных токенов × ставке входа плюс среднему числу выходных × ставке выхода (в единицах тарифа). Фактический тариф и остаток пакета не подтверждены. Ниже прогноз токенов по HTTP 200 основной серии, без повторных запросов.',
           '| Модель | Средний вход | Средний выход | 4500 вход/выход | 10000 вход/выход | Цена разбора / 4500 / 10000 |',
           '|---|---|---|---|---|---|']
    for model,e in extra.items():
        a=e['input_tokens']/e['input_token_coverage'] if e['input_token_coverage'] else None
        b=e['output_tokens']/e['output_token_coverage'] if e['output_token_coverage'] else None
        f=lambda v,n=1: 'н/д' if v is None else f'{round(v*n):,}'.replace(',', ' ')
        lines.append(f"| {model} | {f(a)} | {f(b)} | {f(a,4500)} / {f(b,4500)} | {f(a,10000)} / {f(b,10000)} | н/д / н/д / н/д |")
    return lines


def subgroup_table(rows,cases,models):
    groups={'A (корректные)':{c['case_id'] for c in cases.values() if c['group']=='A'},'Б (уточнения)':{c['case_id'] for c in cases.values() if c['group']=='B'},'В (сложные)':{c['case_id'] for c in cases.values() if c['group']=='C'}}
    lines=['## Сценарии и сложные условия','| Модель | Группа | Завершено | Корректный операционный допуск/остановка | Без решения parse |','|---|---|---|---|---|']
    for model in models:
        for group,ids in groups.items():
            selected=[r for r in rows if r['model']==model and r['mode']=='masked' and r['case_id'] in ids and r.get('event')=='finished']
            correct=sum(bool(r.get('pipeline',{}).get('dispatch'))==cases[r['case_id']]['expected_dispatch'] for r in selected)
            lines.append(f"| {model} | {group} | {len(selected)}/10 | {fraction(correct,len(selected))} | {sum('pipeline' not in r for r in selected)} |")
    lines+=['Условия отрицания, неполной и противоречивой информации: exp-05, 06, 14–19, 21–23, 26. Проверяются оба флага независимо, включая правильное отсутствие при неопределённости.','| Модель | Правильных флагов из проверяемых | Всего проверок флагов | Отсутствие результата по флагам |','|---|---|---|---|']
    ids={f'exp-{i:02}' for i in (5,6,14,15,16,17,18,19,21,22,23,26)}
    for model in models:
        selected=[r for r in rows if r['model']==model and r['mode']=='masked' and r['case_id'] in ids]
        observed=[r.get('raw_extraction',{}).get(p,{}).get('outcome','no_response') for r in selected for p in ('execution_conditions.wheels_locked','execution_conditions.access_restricted')]
        lines.append(f"| {model} | {sum(v in {'correct_fact','correct_absence'} for v in observed)} | {len(observed)} | {observed.count('no_response')} |")
    return lines
