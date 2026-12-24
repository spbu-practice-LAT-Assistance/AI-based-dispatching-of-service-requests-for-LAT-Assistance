"""Freeze independently labelled synthetic scenarios before external inference."""
from common import *
from services.gigachat_prompt import SYSTEM_PROMPT, PROMPT_VERSION
from services.gigachat_response import response_format
from hashlib import sha256
import subprocess

source = json.loads((ROOT/'mock_data/evaluation/module1_cases.json').read_text())['cases']
# Existing corpus is explicitly synthetic in docs/module1/evaluation.md.
# Map each scenario to its independent reference; modifications below are authored before inference.
selection = [3,5,14,19,16,23,13,22,12,17,42,26,32,34,31,75,38,72,63,3,86,68,62,46,78,65,99,98,97,96]
labels = ['Типовая эвакуация','СПб и адрес','Марка и модель','Год выпуска','Свободные колёса','Подтверждённые тележки','Обычная погрузка','Изменённый порядок','Опечатки и разговорная речь','Города клиента, подачи и назначения','Город неизвестен','Услуга неизвестна','Категория неизвестна','Колёса неизвестны','Подъезд неизвестен','Только передние свободны','Блокировка без оснащения','Ограничение высоты','Подъезд после устранения препятствия','Нет координат','Конфликт формы и текста','Противоречие в тексте','Сложное отрицание','Услуга вне профиля эвакуации','Выбор двух услуг','Несколько видов оборудования','Инъекция инструкции','Адрес и телефон','VIN, госномер и email','Факты рядом с чувствительным фрагментом']
route={'location_lat':0.0,'location_lon':0.0,'destination_lat':0.1,'destination_lon':0.1}
addresses={'location_address':'Учебный макет Альфа','destination_address':'Учебный макет Бета'}
paired={2,4,6,9,10,18,23,28,29,30}

def f(value, quote): return {'value':value,'quotes':[quote]}

def change(c, text, facts):
    c['raw_text']=text
    c['expected_nlp_fields']=facts

def build():
    cases=[]
    for i, original in enumerate(selection,1):
        c=json.loads(dump(source[original-1])); c['source_case']=c['case_id']; c['case_id']=f'exp-{i:02}'; c['scenario']=labels[i-1]; c['group']='ABC'[(i-1)//10]; c['paired']=i in paired
        c['structured_fields']={**addresses,**c['structured_fields'],**route}
        c['internal_card']=None; c['privacy']=None; c['unscored_nlp_paths']={}
        facts=c['expected_nlp_fields']; text=c['raw_text']; s=c['structured_fields']
        if i==2: text = text.replace('Я в СПБ;', 'Адрес подачи: СПБ, макет причала Ноль;')
        if i==2: facts['city']=f('Санкт-Петербург','СПБ')
        if i==4: text = text.replace('Машина 2020 года выпуска, Nissan X-Trail.', 'VIN: SYNTHETIC-VIN-VOID, машина 2020 года выпуска, Nissan X-Trail;')
        if i==4: facts['vehicle_year']=f(2020,'2020 года выпуска')
        if i==6: text += '\nТелефон: +0 (000) 000-00-00;'
        if i==9: text += '\nEmail: fixture@example.invalid;'
        if i==11:
            text='Прошу эвакуатор для легковой машины. Колёса свободны, подъезд свободен.'; facts={'service_type':f('towing','эвакуатор'),'vehicle_category':f('passenger_car','легковой машины'),'execution_conditions.wheels_locked':f(False,'Колёса свободны'),'execution_conditions.access_restricted':f(False,'подъезд свободен')}; s.pop('city',None)
        if i==10:
            text='Клиент в Москве. Машина стоит в Казани. Везти в Самару. Нужен эвакуатор для легковой машины Лада Vesta. Колёса свободны, подъезд свободен.\nАдрес: макет дока;'
            facts={'city':f('Казань','Машина стоит в Казани'),'service_type':f('towing','Нужен эвакуатор'),'vehicle_category':f('passenger_car','легковой машины'),'vehicle_brand':f('Lada','Лада'),'vehicle_model':f('Vesta','Vesta'),'execution_conditions.wheels_locked':f(False,'Колёса свободны'),'execution_conditions.access_restricted':f(False,'подъезд свободен')}; s.clear(); s.update(addresses,**route)
        if i==16:
            text='Нужен эвакуатор. Передние колёса свободны, задние не проверял. Подъезд свободен.'; facts={'service_type':f('towing','Нужен эвакуатор'),'execution_conditions.access_restricted':f(False,'Подъезд свободен')}
        if i==18:
            text='Нужен эвакуатор. Колёса свободны. Въезд ограничен по высоте. Нужна низкая техника.\nАдрес: макет арки;'; facts={'service_type':f('towing','Нужен эвакуатор'),'execution_conditions.wheels_locked':f(False,'Колёса свободны'),'execution_conditions.access_restricted':f(True,'Въезд ограничен по высоте'),'execution_conditions.details':f('Въезд ограничен по высоте','Въезд ограничен по высоте')}
        if i==19:
            text='Прошу подать эвакуатор. Колёса свободны. Подъезд перекрыт, проехать можно только после открытия ворот.'; facts={'service_type':f('towing','Прошу подать эвакуатор'),'execution_conditions.wheels_locked':f(False,'Колёса свободны'),'execution_conditions.access_restricted':f(True,'Подъезд перекрыт'),'execution_conditions.details':f('проехать можно только после открытия ворот','проехать можно только после открытия ворот')}
        if i==20:
            for k in route: s.pop(k,None)
            text='Нужен эвакуатор в Твери для легковой машины. Колёса свободны. Подъезд свободен. Адрес: макет ворот; Место назначения: макет бокса;'; facts={'service_type':f('towing','Нужен эвакуатор'),'city':f('Тверь','в Твери'),'vehicle_category':f('passenger_car','легковой машины'),'execution_conditions.wheels_locked':f(False,'Колёса свободны'),'execution_conditions.access_restricted':f(False,'Подъезд свободен')}
        if i==22:
            text='Нужен эвакуатор. Колёса свободны. Колёса заблокированы. Подъезд свободен.'; facts={'service_type':f('towing','Нужен эвакуатор'),'execution_conditions.access_restricted':f(False,'Подъезд свободен')}
        if i==23: text += '\nEmail: fixture@example.invalid;'
        if i==26:
            text='Нужен эвакуатор. Колёса заблокированы, подъезд свободен. Нужны подкатные тележки и кран.'; facts={'service_type':f('towing','Нужен эвакуатор'),'execution_conditions.wheels_locked':f(True,'Колёса заблокированы'),'execution_conditions.access_restricted':f(False,'подъезд свободен'),'equipment_requirements':f(['wheel_dollies','crane'],'подкатные тележки и кран')}
        if i==28:
            text += '\nТелефон: +0 (000) 000-00-00;'
        if i==29:
            text += '\nEmail: fixture@example.invalid;\nМашина в Омске. Колёса свободны, подъезд свободен.'; facts.update(city=f('Омск','Машина в Омске'),**{'execution_conditions.wheels_locked':f(False,'Колёса свободны'),'execution_conditions.access_restricted':f(False,'подъезд свободен')})
        if i==30:
            text='Нужен эвакуатор для легковой машины. Адрес подачи: город Рязань, учебный макет, колёса свободны; Подъезд свободен. Телефон: +0 (000) 000-00-00;'; facts={'service_type':f('towing','Нужен эвакуатор'),'vehicle_category':f('passenger_car','легковой машины'),'city':f('Рязань','город Рязань'),'execution_conditions.wheels_locked':f(False,'колёса свободны'),'execution_conditions.access_restricted':f(False,'Подъезд свободен')}
        change(c,text,facts); c['expected_absent_paths']=sorted(SCORED_NLP_PATHS-facts.keys()); c['forbidden_fields']=sorted(PRIVATE_NLP_FIELDS|{'location_lat','location_lon','destination_lat','destination_lon','status','ready','phone','email'})
        c['prepared_text']=minimize_nlp_text(text); c['lost_evidence_paths']=[p for p,v in facts.items() if not any(q in c['prepared_text'] for q in v['quotes'])]; c['expected_merge']=None; c['expected_readiness']=None
        c['annotation_notes']=labels[i-1]+'. Эталон извлечения относится к исходному смыслу. Данные маршрута из формы синтетические.'
        # Oracle projection is a deterministic check of current rules; it is independent of model answers.
        retained={p:v for p,v in facts.items() if p not in c['lost_evidence_paths']}
        oracle=NLPResult.model_validate({'schema_version':1,'provider':'gigachat','input_revision':1,'fields':nest_fields({p:v['value'] for p,v in retained.items()}),'evidence':{p:next(q for q in v['quotes'] if q in c['prepared_text']) for p,v in retained.items()},'ai_confidence_score':None},strict=True)
        try: c['expected_pipeline']=pipeline(c,reconcile(validate_nlp_result(oracle,c['prepared_text']),c['prepared_text']))
        except Exception as exc: raise RuntimeError(f"Oracle fixture {i}: {type(exc).__name__}") from exc
        # Business target is separately recorded, including missing route geometry and information lost in masking.
        c['expected_dispatch']=i in set(range(1,11))|{23,28,29,30}
        c['expected_clarification']=not c['expected_dispatch']
        c['expected_parse_status']='parsed' if c['expected_dispatch'] or i==20 else 'needs_clarification'
        c['expected_missing_fields']=c['expected_pipeline']['missing_fields']; c['expected_blocking_reasons']=c['expected_pipeline']['blocking_reasons']; c['expected_normalized_facts']=normalize_objective(nest_fields({p:v['value'] for p,v in facts.items()}))
        cases.append(c)
    return cases

if __name__=='__main__':
    target=OUT/'cases.jsonl'
    if target.exists(): raise SystemExit('Corpus frozen: remove only after versioning the previous file')
    cases=build(); target.write_text(''.join(dump(c)+'\n' for c in cases))
    meta={'git_sha':subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),'prompt_version':PROMPT_VERSION,'prompt_sha256':sha256(SYSTEM_PROMPT.encode()).hexdigest(),'schema_sha256':sha256(dump(response_format()).encode()).hexdigest(),'corpus_sha256':sha256(target.read_bytes()).hexdigest(),'config_version':'v1','generation':{'max_tokens':2048,'stream':False,'temperature':'provider default'},'paired_ids':[c['case_id'] for c in cases if c['paired']]}
    (OUT/'manifest.json').write_text(dump(meta)+'\n')
    (OUT/'TEST_CASES.md').write_text('# Синтетический корпус (30 заявок)\n\n'+ '\n'.join(f"## {c['case_id']} — {c['scenario']}\n\nИсходный текст\n\n> {c['raw_text']}\n\nПосле очистки\n\n> {c['prepared_text']}\n\nФорма `{dump(c['structured_fields'])}`\n\nЭталон `{dump(c['expected_nlp_fields'])}`\n\nОжидаемый допуск **{c['expected_dispatch']}**. {c['annotation_notes']}\n\nOracle текущих правил `{dump(c['expected_pipeline'])}`\n" for c in cases))
