"""Local assertions only. No simulated answers are persisted as provider observations."""
from run import load_cases, assess
from common import *
from services.gigachat_response import response_format


def main():
    cases=load_cases()
    assert len(cases)==30 and len({c['case_id'] for c in cases})==30
    assert sum(c['paired'] for c in cases)==10
    for case in cases:
        assert minimize_nlp_text(case['raw_text'])==case['prepared_text']
        assert minimize_nlp_text(case['prepared_text'])==case['prepared_text']
        assert set(case['expected_nlp_fields'])|set(case['expected_absent_paths'])==SCORED_NLP_PATHS
        for fact in case['expected_nlp_fields'].values(): assert all(q in case['raw_text'] for q in fact['quotes'])
        retained={p:v for p,v in case['expected_nlp_fields'].items() if p not in case['lost_evidence_paths']}
        content={'fields':nest_fields({p:{'value':v['value'],'evidence':next(q for q in v['quotes'] if q in case['prepared_text'])} for p,v in retained.items()})}
        envelope={'choices':[{'finish_reason':'stop','message':{'role':'assistant','content':dump(content)}}]}
        row=assess(case,dump(envelope).encode(),case['prepared_text'])
        assert row['schema_valid'] and row['adapter_valid'] and row['status']=='processed',(case['case_id'],row.get('diagnostic'))
        assert row['pipeline']['dispatch']==case['expected_pipeline']['dispatch']
    assert next(c for c in cases if c['case_id']=='exp-20')['expected_pipeline']['dispatch_reason']=='route_geometry_required'
    assert any(c['lost_evidence_paths'] for c in cases)
    assert not assess(cases[0],b'invalid',cases[0]['prepared_text'])['json_valid']
    print('PASS: 30 fixtures, 10 pairs, schema, evidence, reconciliation, parse and dispatch; invalid JSON rejection. No external calls.')

if __name__=='__main__': main()
