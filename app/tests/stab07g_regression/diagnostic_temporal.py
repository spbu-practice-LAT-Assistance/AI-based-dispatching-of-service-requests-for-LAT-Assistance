"""Clock and ownership observations across real PostgreSQL lock waits."""
import asyncio
from contextvars import ContextVar
from datetime import timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSessionTransaction

from diagnostic_common import Fixture, emit, pid, wait_blocked, wait_clock
from models.assignment import Assignment, AssignmentAttempt
from models.contractor import Contractor
from models.dispatch_operation import DispatchOperation
from models.sla_case import SlaCase, SlaStage
from services.assignment_service import AttemptExpiredError, DispatchOwnershipLost
from services.request_dispatch import RequestDispatchService
from test_clarification_concurrency import bounded_tasks


class Temporal(Fixture):
    async def set_deadlines(self, assignment, deadline):
        async with self.sessions.begin() as db:
            attempt=await db.get(AssignmentAttempt,UUID(assignment['attempts'][0]['id']))
            row=await db.get(Assignment,UUID(assignment['id']))
            attempt.expires_at=deadline
            row.window_expires_at=deadline+timedelta(seconds=5)

    async def offer_clock_readback(self, assignment):
        async with self.sessions() as db:
            attempt=await db.get(AssignmentAttempt,UUID(assignment['attempts'][0]['id']))
            row=await db.get(Assignment,UUID(assignment['id']))
            return dict(deadline=attempt.expires_at,offered_at=attempt.offered_at,responded_at=attempt.responded_at,
                        late_response_at=attempt.late_response_at,completed_at=row.completed_at)

    async def accept(self, assignment, **kwargs):
        return await self.assignment.accept_attempt(UUID(assignment['id']),UUID(assignment['attempts'][0]['id']),**kwargs)

    async def test_tm01_before_deadline(self):
        request,contractors,assignment=await self.open_offer()
        await self.accept(assignment)
        state=await self.committed(request,contractors)
        clock=await self.offer_clock_readback(assignment)
        emit('TM-01',clock=clock,committed=state)
        self.assertLess(clock['responded_at'],clock['deadline'])
        self.assertEqual(state['assignments'][0]['reservation_state'],'reserved')

    async def test_tm02_lock_spans_deadline(self):
        from services import assignment_service
        original=assignment_service._utc_now
        for iteration,lock in enumerate(('request','request','contractor','contractor'),1):
            with self.subTest(iteration=iteration,lock=lock):
                request,contractors,assignment=await self.open_offer()
                deadline=await self.db_time()+timedelta(seconds=1)
                await self.set_deadlines(assignment,deadline)
                captured=[]

                def clock(now=None):
                    value=original(now)
                    captured.append(value)
                    return value

                with patch.object(assignment_service,'_utc_now',clock):
                    async with bounded_tasks() as start:
                        async with self.sessions.begin() as holder:
                            if lock=='request':
                                await self.lock_request_row(holder,request)
                            else:
                                await holder.get(Contractor,contractors[0],with_for_update=True)
                            holder_pid=await pid(holder)
                            task=start(self.accept(assignment))
                            blocked=await wait_blocked(self.sessions,holder_pid)
                            release=await wait_clock(self.sessions,deadline+timedelta(milliseconds=5))
                        try:
                            await task
                            result='accepted'
                        except AttemptExpiredError:
                            result='attempt_expired'
                stored=await self.committed(request,contractors)
                clock_data=await self.offer_clock_readback(assignment)
                emit('TM-02',iteration=iteration,lock=lock,postgres_wait=blocked,captured=captured,
                     release_clock=release,result=result,stored=stored,clock=clock_data)
                self.assertLess(captured[0],deadline)
                self.assertGreater(release,deadline)
                self.assertEqual(result,'accepted')
                self.assertEqual(clock_data['responded_at'],captured[0])

    async def test_tm03_exact_boundary(self):
        for offset in (-1,0,1):
            with self.subTest(offset=offset):
                request,contractors,assignment=await self.open_offer()
                deadline=await self.db_time()+timedelta(seconds=5)
                await self.set_deadlines(assignment,deadline)
                now=deadline+timedelta(microseconds=offset)
                try:
                    await self.accept(assignment,now=now)
                    result='accepted'
                except AttemptExpiredError:
                    result='attempt_expired'
                state=await self.committed(request,contractors)
                emit('TM-03',offset_us=offset,now=now,clock=await self.offer_clock_readback(assignment),
                     result=result,stored=state)
                self.assertEqual(result,'accepted' if offset<0 else 'attempt_expired')

    async def test_tm04_competing_timeout_both_lock_orders(self):
        for first in ('accept','timeout'):
            with self.subTest(first=first):
                request,contractors,assignment=await self.open_offer()
                deadline=await self.db_time()+timedelta(seconds=5)
                await self.set_deadlines(assignment,deadline)
                gate, acquired=asyncio.Event(),asyncio.Event()
                original=self.assignment._lock_assignment_context
                holder=None
                target=UUID(assignment['id'])

                async def observe(db,assignment_id):
                    nonlocal holder
                    result=await original(db,assignment_id)
                    if assignment_id==target and asyncio.current_task().get_name()==first:
                        holder=await pid(db)
                        acquired.set()
                        await gate.wait()
                    return result

                async def accepting():
                    try:
                        await self.accept(assignment,now=deadline-timedelta(microseconds=1))
                        return 'accepted'
                    except AttemptExpiredError:
                        return 'attempt_expired'

                async def expiring():
                    return await self.assignment.process_expired_attempts(now=deadline)

                actors={'accept':accepting,'timeout':expiring}
                second='timeout' if first=='accept' else 'accept'
                async with bounded_tasks() as start:
                    patcher = patch.object(self.assignment,'_lock_assignment_context',observe)
                    self.addCleanup(patcher.stop)
                    patcher.start()
                    one=start(actors[first]()); one.set_name(first)
                    await acquired.wait()
                    two=start(actors[second]()); two.set_name(second)
                    lock=await wait_blocked(self.sessions,holder)
                    gate.set()
                    results={first:await one,second:await two}
                    patcher.stop()
                state=await self.committed(request,contractors)
                emit('TM-04',first=first,wait=lock,actor_results=results,stored=state,
                     clock=await self.offer_clock_readback(assignment))
                self.assertEqual(results['accept'],'accepted' if first=='accept' else 'attempt_expired')
                self.assertEqual(state['capacity'][contractors[0]],int(first=='accept'))

    async def test_tm05_claim_wait_and_delayed_commit(self):
        self.config.DISPATCH_LEASE_SECONDS=2
        for repeat in (1,2):
            request,contractors=await self.card(1)
            claims=RequestDispatchService(self.sessions,self.config)
            token=uuid4()
            target_revision=1
            ready,proceed=asyncio.Event(),asyncio.Event()
            original=AsyncSessionTransaction.__aexit__
            evidence={}
            is_claim=ContextVar('stab06g_claim',default=False)

            async def claim():
                marker=is_claim.set(True)
                try:
                    return await claims.claim_dispatch(request,owner_token=token)
                finally:
                    is_claim.reset(marker)

            async def delay(tx,exc_type,exc,tb):
                if is_claim.get() and exc_type is None:
                    evidence['transaction_times']=(await tx.session.execute(select(func.transaction_timestamp(),
                        func.statement_timestamp(),func.clock_timestamp()))).one()._asdict()
                    operation=await tx.session.scalar(select(DispatchOperation).where(DispatchOperation.request_id==request))
                    evidence.update(precommit_pid=await pid(tx.session),acquired=operation.updated_at,started=operation.created_at,
                                    lease_expires_at=operation.lease_expires_at,deadline=operation.deadline_at)
                    ready.set()
                    await proceed.wait()
                return await original(tx,exc_type,exc,tb)

            async with bounded_tasks() as start:
                patcher = patch.object(AsyncSessionTransaction,'__aexit__',delay)
                self.addCleanup(patcher.stop)
                patcher.start()
                async with self.sessions.begin() as holder:
                    await self.lock_request_row(holder,request)
                    holder_pid=await pid(holder)
                    task=start(claim()); task.set_name('G-claim')
                    evidence['request_wait']=await wait_blocked(self.sessions,holder_pid)
                    evidence['before_lock_release']=await self.db_time()
                gate=start(ready.wait())
                done,_=await asyncio.wait((task,gate),return_when=asyncio.FIRST_COMPLETED)
                if task in done:
                    await task
                    self.fail('Claim committed without reaching the synthetic pre-commit gate')
                evidence['visible_before_commit']=(await self.committed(request,contractors))['operation']
                evidence['release_commit']=await wait_clock(self.sessions,evidence['lease_expires_at']+timedelta(milliseconds=5))
                proceed.set()
                snapshot=await task
                patcher.stop()
            durable=await self.committed(request,contractors)
            with self.assertRaises(DispatchOwnershipLost):
                await self.assignment._run_owned_dispatch(snapshot,token)
            await self.assignment.recover_dispatch(request,target_revision)
            recovered=await self.committed(request,contractors)
            emit('TM-05',repeat=repeat,timings=evidence,durable=durable,recovered=recovered)
            self.assertIsNone(evidence['visible_before_commit'])
            self.assertGreaterEqual(evidence['acquired'],evidence['before_lock_release'])
            self.assertEqual(evidence['lease_expires_at']-evidence['acquired'],timedelta(seconds=2))
            self.assertLess(durable['operation']['lease_expires_at'],evidence['release_commit'])
            self.assertEqual((recovered['operation']['status'],recovered['operation']['attempt_count']),('completed',2))

    async def test_tm06_heartbeat_expiry_and_recovery(self):
        request,contractors=await self.card(1)
        self.config.DISPATCH_LEASE_SECONDS=2
        token=uuid4()
        snapshot=await RequestDispatchService(self.sessions,self.config).claim_dispatch(request,owner_token=token)
        initial=await self.committed(request,contractors)
        self.assertTrue(await self.assignment._renew_dispatch_lease(snapshot,token))
        renewed=await self.committed(request,contractors)
        lease=renewed['operation']['lease_expires_at']
        async with bounded_tasks() as start:
            async with self.sessions.begin() as holder:
                await self.lock_request_row(holder,request)
                holder_pid=await pid(holder)
                renewal=start(self.assignment._renew_dispatch_lease(snapshot,token))
                wait=await wait_blocked(self.sessions,holder_pid)
                release=await wait_clock(self.sessions,lease+timedelta(milliseconds=5))
                recovery=start(self.assignment.recover_dispatch(request,snapshot.revision))
            renewal_result=await renewal
            await recovery
        recovered=await self.committed(request,contractors)
        stale=await self.assignment._renew_dispatch_lease(snapshot,token)
        emit('TM-06',initial=initial,renewed=renewed,postgres_wait=wait,release_clock=release,
             blocked_renewal_result=renewal_result,recovered=recovered,stale_renewal=stale)
        self.assertGreater(lease,initial['operation']['lease_expires_at'])
        self.assertFalse(renewal_result or stale)
        self.assertEqual(recovered['operation']['attempt_count'],2)

    async def test_tm07_completion_uses_entry_clock(self):
        from routers import sla as route
        request,contractors,assignment=await self.open_offer()
        await self.accept(assignment)
        deadline=await self.db_time()+timedelta(seconds=1)
        async with self.sessions.begin() as db:
            control=await db.scalar(select(SlaCase).where(SlaCase.request_id==request,SlaCase.stage==SlaStage.EXECUTION))
            control.deadline=deadline
        original=route.utcnow
        captured=[]
        def clock():
            now=original(); captured.append(now); return now
        async with bounded_tasks() as start:
            patcher = patch.object(route,'utcnow',clock)
            self.addCleanup(patcher.stop)
            patcher.start()
            async with self.sessions.begin() as holder:
                await self.lock_request_row(holder,request)
                holder_pid=await pid(holder)
                task=start(self.client.post(f'/api/v1/requests/{request}/complete'))
                blocked=await wait_blocked(self.sessions,holder_pid)
                release=await wait_clock(self.sessions,deadline+timedelta(milliseconds=5))
            response=await task
            patcher.stop()
        stored=await self.committed(request,contractors)
        ack=await self.db_time()
        emit('TM-07',deadline=deadline,entry_clock=captured,postgres_wait=blocked,release_clock=release,
             after_commit_clock=ack,response=dict(status=response.status_code,body=response.json()),stored=stored)
        self.assertEqual(response.status_code,200,response.text)
        self.assertLess(captured[0],deadline)
        self.assertGreater(release,deadline)
        self.assertIs(response.json()['deadline_met'],True)
