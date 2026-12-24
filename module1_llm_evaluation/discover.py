"""Authenticated catalog only, respecting the shared persisted quota."""
import asyncio
import fcntl
import os
import httpx
from common import OUT
from provider_ai1ab import AI1abTransport


async def main():
    if not os.environ.get('AI1AB_API_KEY'): raise SystemExit('Set AI1AB_API_KEY')
    # Catalog is a documented endpoint; reuse limiter without requiring model configuration.
    limiter=object.__new__(AI1abTransport); limiter.state=OUT/'.ai1ab_limit.json'
    with (OUT/'.run.lock').open('w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        await limiter.wait(); limiter.reserve()
        async with httpx.AsyncClient(timeout=30,follow_redirects=False,trust_env=False) as client:
            response=await client.get('https://llm.ai-1ab.ru/v1/models',headers={'Authorization':'Bearer '+os.environ['AI1AB_API_KEY']})
            print('HTTP',response.status_code)
            if response.status_code==200:
                for entry in response.json().get('data',[]): print(entry.get('id'))
            elif response.status_code==429:
                from email.utils import parsedate_to_datetime
                import time
                raw=response.headers.get('Retry-After','33')
                try: delay=float(raw)
                except ValueError:
                    try: delay=parsedate_to_datetime(raw).timestamp()-time.time()
                    except (ValueError,TypeError): delay=33
                limiter.reserve(delay)


if __name__=='__main__': asyncio.run(main())
