"""Sequential, resumable experiment. Never calls DB, routing or notification APIs."""
import argparse
import asyncio
import fcntl
import hashlib
import time
from datetime import datetime, timezone
from common import *
from evaluation.metrics import extraction_summary
from nlp_config import NLPSettings
from services.gigachat import GigaChatNLPAdapter, _decode_object
from services.gigachat_prompt import SYSTEM_PROMPT, PROMPT_VERSION
from services.gigachat_response import response_format, unpack_response
from services.nlp import NLPInvalidResult
from services.nlp_text import REDACTION_MARKER
from pydantic import ValidationError
from provider_ai1ab import AI1abTransport
from dotenv import dotenv_values

MODELS=('gigachat','stable','testing')
RESULTS=OUT/'results.jsonl'


def load_cases():
    manifest=json.loads((OUT/'manifest.json').read_text())
    if hashlib.sha256((OUT/'cases.jsonl').read_bytes()).hexdigest()!=manifest['corpus_sha256']:
        raise SystemExit('Corpus hash mismatch')
    if hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest()!=manifest['prompt_sha256'] or hashlib.sha256(dump(response_format()).encode()).hexdigest()!=manifest['schema_sha256']:
        raise SystemExit('Prompt/schema hash mismatch')
    return [json.loads(line) for line in (OUT/'cases.jsonl').read_text().splitlines()]


def rows():
    return [json.loads(line) for line in RESULTS.read_text().splitlines()] if RESULTS.exists() else []


def append(row):
    with RESULTS.open('a', encoding='utf-8') as file:
        file.write(dump(row)+'\n'); file.flush(); os.fsync(file.fileno())


def assess(case, raw, sent):
    row={'json_valid':False,'schema_valid':False,'adapter_valid':False,'sensitive_response':False}
    try:
        envelope=_decode_object(raw)
        content=envelope['choices'][0]['message']['content']
        payload=_decode_object(content); row['json_valid']=True
    except (NLPInvalidResult, KeyError, TypeError, IndexError):
        row['diagnostic']='invalid_json_or_envelope'; return row
    # Do not persist provider text if it contains identifiers/markers. Store only safe path diagnostics.
    row['contains_redaction_marker']=REDACTION_MARKER.search(dump(payload)) is not None
    row['sensitive_response']=contains_sensitive_nlp_text(payload)
    row['forbidden_response_fields']=sorted(set(payload.get('fields',{})) - (SCORED_NLP_PATHS | {'execution_conditions'})) if isinstance(payload.get('fields'),dict) else []
    if not row['sensitive_response'] and not row['forbidden_response_fields']:
        row['raw_response']=payload
    try:
        fields,evidence=unpack_response(payload)
        NLPFields=__import__('schemas.nlp',fromlist=['NLPFields']).NLPFields
        NLPFields.model_validate(fields,strict=True)
        row['schema_valid']=all(isinstance(q,str) and bool(q.strip()) for q in evidence.values())
        row['raw_extraction']=score_extraction(case_object(case),fields)
        required={p for p in SCORED_NLP_PATHS if get_path(fields,p) is not None}
        formal={p:bool(evidence.get(p) and evidence[p] in sent and not REDACTION_MARKER.search(evidence[p])) for p in required}
        # Conservative semantic proxy: a gold quote must be contained in the returned quote,
        # which must also match the expected fact. Other interpretations require human review.
        expected=case['expected_nlp_fields']
        semantic={p: (None if p not in expected or not formal[p] else any(q in evidence[p] for q in expected[p]['quotes']) and (row['raw_extraction'].get(p,{}).get('outcome')=='correct_fact' if p in row['raw_extraction'] else get_path(fields,p)==expected[p]['value'])) for p in required}
        row.update(formal_evidence=formal,semantic_evidence_proxy=semantic)
        result=GigaChatNLPAdapter._result(raw,sent,1)
        row['adapter_valid']=True
        row['adapter_extraction']=score_extraction(case_object(case),result.fields.model_dump(exclude_unset=True))
        if not row['sensitive_response']: row['adapter_response']=result.model_dump(exclude_unset=True)
        # Production reconciliation sees prepared text in A. In B it sees synthetic control text only here.
        checked=reconcile(result,sent)
        row['pipeline']=pipeline(case,checked)
        row['status']='processed'
    except (NLPInvalidResult, ValidationError) as exc:
        row['diagnostic']=getattr(getattr(exc,'diagnostic',None),'value',None) or type(exc).__name__
    except Exception as exc:
        row['diagnostic']=type(exc).__name__
    return row


class ResearchGigaChat(GigaChatNLPAdapter):
    """Use production auth and payload; bypass minimization only in frozen synthetic controls."""
    def __init__(self, settings):
        super().__init__(settings); self.http_status=None; self.attempts=0
    async def _post(self,url,limit,**kwargs):
        if url==self._chat_url:
            if self.attempts >= 1: raise RuntimeError("no_automatic_generation_retry")
            self.attempts+=1
        status,raw=await super()._post(url,limit,**kwargs)
        if url==self._chat_url: self.http_status=status
        return status,raw


async def execute(chosen, smoke_only=False):
    cases=load_cases(); existing=rows(); latest={r['id']:r for r in existing}
    # Auth/config failure before any generation is safe to retry after fixing configuration.
    done={ident for ident,r in latest.items() if not (r.get('event')=='finished' and r.get('attempts')==0)}
    for name, value in dotenv_values(ROOT / ".env").items():
        if name.startswith("AI1AB_") and value is not None:
            os.environ.setdefault(name, value)
    settings=NLPSettings()
    for model in chosen:
        if model!='gigachat':
            try: adapter=AI1abTransport(OUT,model)
            except ValueError: print(f'{model}: BLOCKED — API contract and authentication not verified'); continue
            model_id=adapter.model
        else:
            if not settings.GIGACHAT_AUTH_KEY:
                print('gigachat: BLOCKED — set GIGACHAT_AUTH_KEY in environment or .env'); continue
            adapter=ResearchGigaChat(settings); model_id=settings.GIGACHAT_MODEL
        if any(r.get('model')==model and (r.get('model_id')!=model_id or r.get('response_mode')!=(adapter.mode if model!='gigachat' else 'schema')) for r in existing):
            await adapter.aclose(); raise SystemExit('Model ID differs from frozen checkpoint')
        try:
            jobs=[(c,'masked') for c in cases]+[(c,'raw_synthetic') for c in cases if c['paired']]
            if smoke_only: jobs=jobs[:1]
            for case,mode in jobs:
                ident=f'v1:{model}:{case["case_id"]}:{mode}'
                if ident in done: continue
                count=sum(r.get('model')==model and r.get('event')=='started' for r in existing)
                if count>=45: break
                sent=case['prepared_text'] if mode=='masked' else case['raw_text']
                if mode=='masked' and minimize_nlp_text(sent)!=sent: raise RuntimeError('unstable minimization')
                base={'id':ident,'model':model,'model_id':model_id,'case_id':case['case_id'],'mode':mode,'config_version':'v1','response_mode':adapter.mode if model!='gigachat' else 'schema','timestamp':datetime.now(timezone.utc).isoformat()}
                if model!='gigachat': await adapter.wait()
                start_record={**base,'event':'started','status':'uncertain'}
                append(start_record); existing.append(start_record); done.add(ident)
                adapter.attempts=0; adapter.http_status=None; started=time.monotonic()
                try:
                    raw=await asyncio.wait_for(adapter._complete(sent) if model=='gigachat' else adapter.complete(sent), settings.GIGACHAT_TIMEOUT_SECONDS if model=='gigachat' else 60)
                    duration=(time.monotonic()-started)*1000
                    result=assess(case,raw,sent)
                    usage=_decode_object(raw).get('usage',{})
                    result.update(input_tokens=usage.get('prompt_tokens'),output_tokens=usage.get('completion_tokens'))
                except Exception as exc:
                    duration=(time.monotonic()-started)*1000
                    result={'diagnostic':getattr(getattr(exc,'diagnostic',None),'value',None) or type(exc).__name__,'status':'uncertain' if adapter.http_status is None and adapter.attempts else 'error'}
                row={**base,'event':'finished','status':'error','duration_ms':duration,'attempts':adapter.attempts,'http_status':adapter.http_status,**result}
                append(row); print(ident,row['status'],flush=True)
                # First generation is the smoke test; avoid wasting quota if transport integration fails.
                if adapter.http_status in {400,401,402,403,404,429} or adapter.attempts==0 or adapter.http_status is None: break
        finally: await adapter.aclose()


if __name__=='__main__':
    parser=argparse.ArgumentParser(); parser.add_argument('--model',choices=(*MODELS,'all'),default='all'); parser.add_argument('--report-only',action='store_true'); parser.add_argument('--smoke-only',action='store_true'); args=parser.parse_args()
    with (OUT/'.run.lock').open('w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if not args.report_only: asyncio.run(execute(MODELS if args.model=='all' else [args.model], args.smoke_only))
        from report import generate
        generate()
