"""Summarize semantic evidence ratings without treating proxy negatives as semantic errors."""
from pathlib import Path
import csv
import json
from collections import Counter

OUT=Path(__file__).resolve().parent


def summarize():
    path=OUT/'semantic_review.csv'
    with path.open(encoding='utf-8-sig',newline='') as f:
        reader=csv.DictReader(f); rows=list(reader); fields=reader.fieldnames
    manual_path=OUT/'semantic_judgments.json'
    judgments=json.loads(manual_path.read_text()) if manual_path.exists() else {}
    metrics={}
    for r in rows:
        key=r['id']+'|'+r['path']; model=r['id'].split(':')[1]; mode=r['id'].split(':')[3]
        if key in judgments:
            r['manual_verdict'],r['comment']=judgments[key]
        elif r['manual_verdict'] in {'pending',''}:
            if r['semantic_proxy']=='True':
                r['manual_verdict']='gold_match'; r['comment']='Автоматическое совпадение эталонного факта и цитаты.'
            elif not r['actual_evidence']:
                r['manual_verdict']='unavailable'; r['comment']='Исходная цитата не сохранена по защитным правилам.'
        metrics.setdefault(model,{}).setdefault(mode,Counter())[r['manual_verdict']]+=1
    with path.open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=fields); writer.writeheader(); writer.writerows(rows)
    totals={}
    for model,modes in metrics.items():
        totals[model]={}
        for mode,counts in modes.items():
            support=counts['gold_match']+counts['supports']; unsupported=counts['insufficient']+counts['contradicts']; den=support+unsupported
            totals[model][mode]={'counts':dict(counts),'semantic_supported':support,'semantic_scored':den,'semantic_rate':support/den if den else None,'all_evidence_rows':sum(counts.values())}
    (OUT/'semantic_metrics.json').write_text(json.dumps(totals,ensure_ascii=False,indent=2)+'\n')
    return totals

if __name__=='__main__': summarize()
