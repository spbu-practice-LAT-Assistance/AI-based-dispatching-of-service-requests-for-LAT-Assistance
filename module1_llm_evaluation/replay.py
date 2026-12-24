"""Re-evaluate saved adapter outputs through the current detached production path.

Preserves the original immutable corpus and request journal. No API calls.
"""
from common import OUT, NLPResult, pipeline, reconcile, dump, json, nest_fields, validate_nlp_result


def replay(cases, rows):
    replays=[]; result=[]
    for r in rows:
        updated=r.copy()
        if 'adapter_response' in r:
            case=cases[r['case_id']]
            sent=case['prepared_text'] if r['mode']=='masked' else case['raw_text']
            try:
                adapted=NLPResult.model_validate(r['adapter_response'])
                final=pipeline(case,reconcile(adapted,sent))
                updated['pipeline']=final
                updated['status']='processed'
                replays.append({'id':r['id'],'status':'replayed','prior_dispatch':r.get('pipeline',{}).get('dispatch'),'prior_parse_status':r.get('pipeline',{}).get('parse_status'),'pipeline':final})
            except Exception as exc:
                updated.pop('pipeline',None); updated['status']='error'; updated['diagnostic']=type(exc).__name__
                replays.append({'id':r['id'],'status':'error','diagnostic':type(exc).__name__})
        elif r.get('adapter_valid'):
            updated.pop('pipeline',None); updated['status']='error'; updated['diagnostic']='adapter_response_unavailable_for_replay'
            replays.append({'id':r['id'],'status':'not_replayable'})
        result.append(updated)
    (OUT/'pipeline_replay.jsonl').write_text(''.join(dump(r)+'\n' for r in replays))
    return result


def oracle_replay(cases):
    oracle_results=[]
    for c in cases.values():
        retained={p:v for p,v in c['expected_nlp_fields'].items() if p not in c['lost_evidence_paths']}
        evidence={p:next(q for q in v['quotes'] if q in c['prepared_text']) for p,v in retained.items()}
        oracle=NLPResult.model_validate({'schema_version':1,'provider':'gigachat','input_revision':1,'fields':nest_fields({p:v['value'] for p,v in retained.items()}),'evidence':evidence,'ai_confidence_score':None})
        final=pipeline(c,reconcile(validate_nlp_result(oracle,c['prepared_text']),c['prepared_text']))
        oracle_results.append({'case_id':c['case_id'],'prior_dispatch':c['expected_pipeline']['dispatch'],'prior_parse_status':c['expected_pipeline']['parse_status'],'pipeline':final})
    (OUT/'oracle_replay.jsonl').write_text(''.join(dump(r)+'\n' for r in oracle_results))
    return {r['case_id']:r['pipeline'] for r in oracle_results}
