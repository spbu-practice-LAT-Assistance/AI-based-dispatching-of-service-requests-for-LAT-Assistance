"""Separate semantic evaluation of open-text fields from objective-code F1."""
from collections import Counter
from csv import DictWriter
from common import OUT, get_path, json

PATHS=('issue_description','execution_conditions.details')


def evaluate(cases,rows):
    p=OUT/'free_text_judgments.json'; judgments=json.loads(p.read_text()) if p.exists() else {}
    result=[]; aggregate={}
    for r in rows:
        fields=r.get('raw_response',{}).get('fields')
        for path in PATHS:
            expected=cases[r['case_id']]['expected_nlp_fields'].get(path,{}).get('value')
            value=get_path(fields,path) if isinstance(fields,dict) else None
            actual=value.get('value') if isinstance(value,dict) else None
            if not isinstance(fields,dict): status='unavailable'
            elif actual is None and expected is None: status='correct_absence'
            elif actual is None: status='missing'
            elif expected is None: status='unexpected'
            elif actual==expected: status='exact'
            else: status='pending'
            key=r['id']+'|'+path; comment=''
            if key in judgments: status,comment=judgments[key]
            result.append({'id':r['id'],'path':path,'expected':expected,'actual':actual,'status':status,'comment':comment})
            aggregate.setdefault(r['model'],{}).setdefault(r['mode'],{}).setdefault(path,Counter())[status]+=1
    with (OUT/'free_text_review.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=DictWriter(f,fieldnames=['id','path','expected','actual','status','comment']);writer.writeheader();writer.writerows(result)
    (OUT/'free_text_metrics.json').write_text(json.dumps(aggregate,ensure_ascii=False,indent=2)+'\n')
    return aggregate
