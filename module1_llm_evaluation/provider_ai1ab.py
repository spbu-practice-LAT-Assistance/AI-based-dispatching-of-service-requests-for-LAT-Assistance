"""Experimental transport, enabled only with a documented compatible API contract.

No endpoint, auth scheme, model ID or structured-output support is assumed.
The caller must supply confirmed values from provider documentation. If its API
is not OpenAI-compatible this transport must be adapted before using credentials.
"""
import asyncio
import json
import os
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse
import httpx
from services.gigachat_prompt import SYSTEM_PROMPT
from services.gigachat_response import response_format


class AI1abTransport:
    def __init__(self, directory: Path, model: str):
        required=('AI1AB_API_KEY','AI1AB_RESPONSE_MODE',f'AI1AB_{model.upper()}_MODEL')
        if any(name not in os.environ or (not os.environ[name] and name!='AI1AB_AUTH_PREFIX') for name in required):
            raise ValueError('unverified_or_missing_ai1ab_contract')
        self.url='https://llm.ai-1ab.ru/v1/chat/completions'; parsed=urlparse(self.url)
        if parsed.scheme!='https' or parsed.hostname!='llm.ai-1ab.ru' or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('invalid_confirmed_url')
        self.model=os.environ[f'AI1AB_{model.upper()}_MODEL']; self.mode=os.environ['AI1AB_RESPONSE_MODE']
        if self.mode not in {'schema','prompt'}: raise ValueError('unsupported_mode')
        self.client=httpx.AsyncClient(timeout=60,follow_redirects=False,trust_env=False,headers={'Authorization':'Bearer '+os.environ['AI1AB_API_KEY']})
        self.state=directory/'.ai1ab_limit.json'; self.http_status=None; self.attempts=0

    async def aclose(self): await self.client.aclose()

    async def wait(self):
        previous=json.loads(self.state.read_text()) if self.state.exists() else {'next_time':0}
        await asyncio.sleep(max(0,previous['next_time']-time.time()))

    def reserve(self, delay=33):
        tmp=self.state.with_suffix('.tmp'); tmp.write_text(json.dumps({'next_time':time.time()+max(33,delay)})); os.replace(tmp,self.state)

    async def complete(self,text):
        self.reserve(); self.attempts+=1
        messages=[{'role':'system','content':SYSTEM_PROMPT},{'role':'user','content':text}]
        payload={'model':self.model,'messages':messages,'stream':False,'max_tokens':2048,'num_retries':0}
        if self.mode=='schema': payload['response_format']={'type':'json_schema','json_schema':{'name':'ms1_extraction','schema':response_format()['schema']}}
        else: messages[0]['content']+='\nJSON Schema: '+json.dumps(response_format()['schema'],ensure_ascii=False)
        response=await self.client.post(self.url,json=payload); self.http_status=response.status_code
        if response.status_code==429:
            retry=response.headers.get('Retry-After','33')
            try: delay=float(retry)
            except ValueError:
                try: delay=parsedate_to_datetime(retry).timestamp()-time.time()
                except (ValueError,TypeError): delay=33
            self.reserve(delay)
        if response.status_code!=200: raise RuntimeError('generation_http_error')
        if len(response.content)>65536: raise RuntimeError('response_too_large')
        return response.content
