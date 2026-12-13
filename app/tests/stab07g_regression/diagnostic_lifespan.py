"""Exercise the real FastAPI lifespan and health through in-process ASGI."""
import asyncio
import os
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from sqlalchemy import select

from diagnostic_common import Fixture, PRIVATE, emit, logs, main
from services.assignment_service import AssignmentService
from services.dispatch_recovery import DispatchRecovery


class Lifespan(Fixture):
    async def test_r23_startup_health_metrics_and_shutdown(self):
        previous=set(asyncio.all_tasks())
        seen={}
        failure_seen=asyncio.Event()
        callbacks=[(AssignmentService,'process_expired_attempts'),(main.sla_service,'process_execution_overdue'),
                  (main.clarification_service,'process_clarifications'),(DispatchRecovery,'run_cycle')]

        def instrument(original,name):
            async def run(*args,**kwargs):
                value=await original(*args,**kwargs)
                seen[name]=seen.get(name,0)+1
                if name=='process_expired_attempts' and seen[name]==1:
                    failure_seen.set()
                    raise RuntimeError(PRIVATE)
                return value
            return run

        with ExitStack() as stack, logs() as sink:
            stack.enter_context(patch.object(main,'engine',self.engine))
            stack.enter_context(patch.object(main.redis_client,'settings',SimpleNamespace(REDIS_URL=os.environ['REDIS_URL'])))
            stack.enter_context(patch.object(main,'TIMEOUT_POLL_INTERVAL_SECONDS',.03))
            stack.enter_context(patch.multiple(main.settings,SLA_OVERDUE_CHECK_ENABLED=True,
                CLARIFICATION_CHECK_ENABLED=True,DISPATCH_RECOVERY_ENABLED=True,SLA_OVERDUE_CHECK_INTERVAL_SECONDS=.03,
                CLARIFICATION_CHECK_INTERVAL_SECONDS=.03))
            for owner,name in callbacks:
                stack.enter_context(patch.object(owner,name,instrument(getattr(owner,name),name)))
            async with asyncio.timeout(8):
                async with main.app.router.lifespan_context(main.app):
                    started=[t for t in asyncio.all_tasks()-previous if not t.done()]
                    while len(seen)<4 or seen.get('process_expired_attempts',0)<2:
                        await asyncio.sleep(.01)
                    plaintext_names=sorted(t.get_coro().__qualname__ for t in started)
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),base_url='http://synthetic') as client:
                        health=await client.get('/health')
                        metrics=await client.get('/metrics')
                    redis_info=await main.redis_client.redis_client.info('server')
                    redis_version=redis_info['redis_version']
                    failures_logged=[r for r in sink.records if 'assignment_timeout failed' in r['message']]
                await asyncio.sleep(0)
        remain=sorted(t.get_coro().__qualname__ for t in asyncio.all_tasks()-previous if not t.done())
        idle=await self.idle_transactions()
        emit('R23',tasks=plaintext_names,cycles=seen,health=dict(status=health.status_code,body=health.json()),
             redis_version=redis_version,metrics=dict(status=metrics.status_code,content_type=metrics.headers['content-type'],
             has_http_requests='http_requests_total' in metrics.text),shutdown=dict(remaining=remain,idle_transactions=idle,
             redis_closed=main.redis_client.redis_client is None,worker_tasks_cancelled=all(t.cancelled() for t in started)),
             logs=failures_logged,private_hits=sink.hits([PRIVATE]))
        self.assertEqual(len(started),4)
        self.assertEqual(health.status_code,200)
        self.assertEqual((health.json()['database'],health.json()['redis']),(True,True))
        self.assertEqual(metrics.status_code,200)
        self.assertIn('http_requests_total',metrics.text)
        self.assertTrue(failure_seen.is_set() and failures_logged)
        self.assertNotIn(PRIVATE,str(failures_logged))
        self.assertFalse(remain or idle)
        self.assertTrue(all(t.cancelled() for t in started))
        self.assertIsNone(main.redis_client.redis_client)
