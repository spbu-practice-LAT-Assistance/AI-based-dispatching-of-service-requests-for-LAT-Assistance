"""Final integrity checks. Never contacts providers or prints credentials."""
from collections import Counter
from hashlib import sha256
from pathlib import Path
import csv
import json
from dotenv import dotenv_values
from common import OUT, ROOT
from run import load_cases


def main():
    cases=load_cases(); expected={(m,c['case_id'],mode) for m in ('gigachat','stable','testing') for c in cases for mode in ('masked','raw_synthetic') if mode=='masked' or c['paired']}
    events=[json.loads(line) for line in (OUT/'results.jsonl').read_text().splitlines()]
    actual={r['id']:r for r in events}; got={(r['model'],r['case_id'],r['mode']) for r in actual.values()}
    finished=[r for r in actual.values() if r['event']=='finished']
    generations=[r for r in events if r['event']=='finished' and r.get('attempts',0)>0]
    repeated=Counter(r['id'] for r in generations if r.get('http_status')==200)
    models=Counter(r['model'] for r in generations)
    csv_ids={r['id'] for r in csv.DictReader((OUT/'results.csv').open(encoding='utf-8-sig'))}
    metrics=json.loads((OUT/'metrics.json').read_text())
    replay=[json.loads(line) for line in (OUT/'pipeline_replay.jsonl').read_text().splitlines()]
    key_values=dotenv_values(ROOT/'.env'); keys=[key_values.get('GIGACHAT_AUTH_KEY'),key_values.get('AI1AB_API_KEY')]
    files=[f for f in OUT.iterdir() if f.is_file() and f.suffix in {'.json','.jsonl','.csv','.md','.py','.png'}]
    leak_count=sum(any(k and k.encode() in f.read_bytes() for k in keys) for f in files)
    coverage={'planned':len(expected),'unique_started':len(actual),'finished':len(finished),'missing':len(expected-got),'unexpected':len(got-expected),'generation_attempts':sum(r['attempts'] for r in generations),'distinct_successful_http_generations':len(repeated),'successful_repeats':sum(n-1 for n in repeated.values()),'generation_counts':dict(models),'csv_id_match':csv_ids==set(actual),'key_matches_in_artifacts':leak_count,'replays':len(replay),'replay_statuses':dict(Counter(r['status'] for r in replay)), 'replay_dispatch_changes':sum(r.get('prior_dispatch')!=r.get('pipeline',{}).get('dispatch') for r in replay if r['status']=='replayed'), 'results_sha256':sha256((OUT/'results.jsonl').read_bytes()).hexdigest()}
    errors=[]
    if coverage['missing'] or coverage['unexpected'] or len(finished)!=len(expected): errors.append('incomplete_coverage')
    if coverage['successful_repeats']: errors.append('duplicate_successful_generation')
    if any(n>45 for n in models.values()): errors.append('generation_budget_exceeded')
    if not coverage['csv_id_match']: errors.append('csv_mismatch')
    if leak_count: errors.append('credential_found')
    for m in ('gigachat','stable','testing'):
        primary=[r for r in actual.values() if r['model']==m and r['mode']=='masked']
        if metrics['main'][m]['attempted']!=len(primary): errors.append('metrics_count_mismatch_'+m)
        if len(metrics['paired'][m]['matched_ids'])!=10: errors.append('incomplete_pairs_'+m)
    coverage['errors']=errors; coverage['ok']=not errors
    (OUT/'verification.json').write_text(json.dumps(coverage,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(coverage,ensure_ascii=False,indent=2))
    if errors: raise SystemExit(1)

if __name__=='__main__': main()
