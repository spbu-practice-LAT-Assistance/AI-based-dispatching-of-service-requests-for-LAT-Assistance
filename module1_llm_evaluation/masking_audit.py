"""Record masking rule categories and lengths without storing matched literals."""
from common import OUT, json
from services.nlp_text import REDACTIONS, REDACTION, minimize_nlp_text
from csv import DictWriter

def audit():
    cases=[json.loads(line) for line in (OUT/'cases.jsonl').read_text().splitlines()]
    result=[]
    for case in cases:
        text=case['raw_text']
        for category,pattern in REDACTIONS:
            for i,match in enumerate(pattern.finditer(text),1):
                result.append({'case_id':case['case_id'],'rule':category or match.lastgroup or 'address','sequence':i,'offset_before_rule':match.start(),'length':len(match.group()),'lost_reference_paths':','.join(case['lost_evidence_paths'])})
            text=pattern.sub(REDACTION,text)
        assert text==case['prepared_text']==minimize_nlp_text(case['raw_text'])
    with (OUT/'masking_audit.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=DictWriter(f,fieldnames=['case_id','rule','sequence','offset_before_rule','length','lost_reference_paths']);writer.writeheader();writer.writerows(result)

if __name__=='__main__': audit()
