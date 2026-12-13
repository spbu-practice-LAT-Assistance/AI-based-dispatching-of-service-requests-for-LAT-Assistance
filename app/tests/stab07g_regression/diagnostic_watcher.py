"""Actual global passes, with failures injected only at named boundaries."""
import asyncio
from datetime import timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

from sqlalchemy import delete, event, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from diagnostic_common import (Fixture, PRIVATE, emit, fields, logs, main, pid,
                               single_tick, sqlstate, wait_blocked, wait_clock)
from models.request_history import RequestStatusHistory
from models.assignment import Assignment, AssignmentStatus
from models.dispatch_operation import DispatchOperation
from models.request import RequestStatus, ServiceRequest
from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason
from services import clarification, sla
from services.dispatch_recovery import DispatchRecovery
from services.module5_client import NotificationServiceError, NotificationStage
from services.request_dispatch import RequestDispatchService
from test_clarification_concurrency import bounded_tasks


class Watcher(Fixture):
    async def due_group(self):
        return [await self.due_offer() for _ in range(3)]

    async def failure_batch(self, case, at, passes):
        group = await self.due_group()
        group.sort(key=lambda item: UUID(item[2]["id"]))
        ids = {request for request, _, _ in group}
        before = await self.batch_snapshot(group)
        original = self.notifications.notify_escalation
        poison = None
        calls = []
        transaction_events = []
        pass_results = []

        class MeasuredSession(Session):
            pass

        def observe_tx(label):
            return lambda db, *args: transaction_events.append(label)

        for name in ('after_begin', 'after_commit', 'after_rollback'):
            event.listen(MeasuredSession, name, observe_tx(name))
        measured = async_sessionmaker(self.engine, sync_session_class=MeasuredSession, expire_on_commit=False)

        async def fail(db, incoming):
            nonlocal poison
            calls.append(incoming.request_id)
            self.assertIn(incoming.request_id, ids)
            result = await original(db, incoming)
            await db.flush()
            if poison is None and len(calls) == at:
                poison = incoming.request_id
            if incoming.request_id == poison:
                try:
                    raise RuntimeError(PRIVATE)
                except RuntimeError as cause:
                    raise NotificationServiceError(NotificationStage.NOTIFY_ESCALATION,
                        category='unexpected', request_id=incoming.request_id,
                        assignment_id=incoming.assignment_id, revision=incoming.request_revision) from cause
            return result

        with patch.object(self.assignment, '_sessions', measured), logs() as sink:
            with patch.object(self.notifications, 'notify_escalation', fail):
                for index in range(passes):
                    calls.clear()
                    transaction_events.clear()
                    with patch.object(main, 'AssignmentService', return_value=self.assignment):
                        await single_tick(main._assignment_timeout_watcher, measured)
                    pass_results.append(dict(pass_number=index+1,calls=list(calls), transactions=list(transaction_events),
                        committed=await self.batch_snapshot(group)))
                    self.assertIn('after_rollback', transaction_events)
                    if index == 0:
                        self.assertEqual(transaction_events.count('after_commit'), 2)
            restored = await self.assignment.process_expired_attempts()
            again = await self.assignment.process_expired_attempts()
        final = await self.batch_snapshot(group)
        emit(case, poison=poison, before=before, passes=pass_results, after_recovery=final,
             restored=restored, again=again, logs=sink.records, idle_transactions=await self.idle_transactions())
        self.assertEqual(poison, group[at-1][0])
        self.assertEqual(restored, [UUID(group[at-1][2]['id'])])
        self.assertEqual(await self.idle_transactions(), 0)
        self.assertTrue(any('assignment_timeout failed' in row['message'] and
                            'code=module5_notify_escalation_failed' in row['message'] and
                            str(poison) in row['message'] for row in sink.records))
        self.assertFalse(any(sink.hits([PRIVATE])[PRIVATE].values()))
        for row in pass_results:
            self.assertEqual(row['committed'][str(poison)],before[str(poison)])
        self.assertFalse(again)
        self.assertTrue(all(sum(s['state']=='escalated' for s in row['sla'])==1 for row in final.values()))
        self.assertTrue(all(len(row['attempts'])==1 for row in final.values()))
        return group, before, pass_results

    async def test_wb01_positive_global_batch(self):
        group = [await self.due_offer(candidates=2, window=False), await self.due_offer(), await self.due_offer()]
        before = await self.batch_snapshot(group)
        with logs() as sink:
            processed = await self.assignment.process_expired_attempts()
        after = await self.batch_snapshot(group)
        emit('WB-01', before=before, processed=processed, after=after, logs=sink.records)
        self.assertEqual(set(processed), {UUID(a['id']) for _,_,a in group})
        self.assertEqual([a['status'] for a in after[str(group[0][0])]['attempts']], ['timeout','offered'])
        self.assertEqual([after[str(r)]['assignments'][0]['status'] for r,_,_ in group[1:]], ['escalated']*2)

    async def test_wb02_first(self):
        group, before, rows = await self.failure_batch('WB-02', at=1, passes=1)
        self.assertEqual(rows[0]['calls'], [item[0] for item in group])
        self.assertEqual([key for key in before if before[key] != rows[0]['committed'][key]],
                         [str(item[0]) for item in group[1:]])

        group = sorted(await self.due_group(), key=lambda item: UUID(item[2]['id']))
        first, *healthy = group
        register = sla.register_escalation
        before = await self.batch_snapshot(group)
        seen = []

        async def fail_local_db(db, **payload):
            if payload['request_id'] == first[0]:
                try:
                    await db.execute(text('SELECT 1 / 0'))
                except DBAPIError as exc:
                    seen.append(sqlstate(exc))
                    raise
            return await register(db, **payload)

        endpoint = '/api/v1/assignments/process-timeouts'
        with patch.object(sla, 'register_escalation', fail_local_db), logs() as sink:
            response = await self.client.post(endpoint)
            untouched = await self.batch_snapshot(group)
            with patch.object(main, 'AssignmentService', return_value=self.assignment):
                await single_tick(main._assignment_timeout_watcher, self.sessions)
        after = await self.batch_snapshot(group)
        retry = await self.client.post(endpoint)
        duplicate = await self.client.post(endpoint)
        self.assertEqual(seen, ['22012','22012'])
        self.assertEqual((response.status_code,retry.status_code,duplicate.status_code),(500,200,200))
        self.assertEqual(untouched,before)
        self.assertEqual(retry.json()['processed_assignment_ids'], [first[2]['id']])
        self.assertEqual(duplicate.json()['processed_count'], 0)
        self.assertEqual(after[str(first[0])], before[str(first[0])])
        self.assertTrue(all(after[str(r)]['assignments'][0]['status']=='escalated' for r,_,_ in healthy))
        self.assertTrue(any('failed category=database' in row['message'] and str(first[0]) in row['message']
                            for row in sink.records))
        self.assertFalse(any(sink.hits(['SELECT 1 / 0'])['SELECT 1 / 0'].values()))
        emit('WB-02',path='manual_timeout_http_and_global_worker',sqlstate=seen,manual_http=response.status_code,
             healthy_from_watcher=[item[2]['id'] for item in healthy],retry=retry.json(),repeat=duplicate.json(),
             logs=sink.records)

    async def test_wb03_persistent(self):
        group, before, rows = await self.failure_batch('WB-03', at=1, passes=3)
        self.assertEqual(len(rows),3)
        self.assertEqual([row['calls'] for row in rows[1:]], [[group[0][0]], [group[0][0]]])
        self.assertEqual([key for key in before if before[key] != rows[0]['committed'][key]],
                         [str(item[0]) for item in group[1:]])
        self.assertEqual(rows[0]['committed'], rows[2]['committed'])

    async def test_wb04_middle(self):
        group, before, rows = await self.failure_batch('WB-04', at=2, passes=1)
        record = rows[0]
        self.assertEqual(record['calls'], [item[0] for item in group])
        self.assertEqual([key for key in before if before[key] != record['committed'][key]],
                         [str(group[0][0]), str(group[2][0])])

    async def test_wb05_cancel_open_transaction(self):
        group = await self.due_group()
        before = await self.batch_snapshot(group)
        original = self.notifications.notify_escalation
        reached = asyncio.Event()
        blocked_pid = None
        baseline_tasks = set(asyncio.all_tasks())

        async def pause(db, incoming):
            nonlocal blocked_pid
            await original(db,incoming)
            await db.flush()
            blocked_pid = await pid(db)
            reached.set()
            await asyncio.Event().wait()

        with patch.object(self.notifications,'notify_escalation',pause):
            async with bounded_tasks() as start:
                task = start(self.assignment.process_expired_attempts())
                await reached.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        after = await self.batch_snapshot(group)
        idle = await self.idle_transactions()
        orphan = [t.get_name() for t in asyncio.all_tasks()-baseline_tasks if not t.done()]
        emit('WB-05', backend=blocked_pid,before=before,after=after,idle_transactions=idle,orphan_tasks=orphan)
        self.assertEqual(after,before)
        self.assertFalse(idle or orphan)

    async def test_wb06_recovery_isolates_persistent_failure(self):
        group = [await self.card(1) for _ in range(3)]
        claims = RequestDispatchService(self.sessions,self.config)
        for request,_ in group:
            await claims.claim_dispatch(request,owner_token=uuid4())
            await self.expire_lease(request)
        poison = group[0][0]
        original = self.assignment._prepare_assignment
        calls = []
        passes = []

        async def prepare(snapshot):
            calls.append(snapshot.id)
            if snapshot.id == poison:
                raise ConnectionError(PRIVATE)
            return await original(snapshot)

        with patch.object(self.assignment,'_prepare_assignment',prepare), logs() as sink:
            worker = DispatchRecovery(self.sessions,self.config,self.assignment)
            for index in range(self.config.DISPATCH_MAX_ATTEMPTS):
                calls.clear()
                await worker.run_cycle()
                current = {str(r):await self.committed(r,cs) for r,cs in group}
                passes.append(dict(pass_number=index+1,calls=list(calls),committed=current))
                record=current[str(poison)]['operation']
                if record['status']=='failed':
                    break
                await wait_clock(self.sessions,record['next_attempt_at'])
        emit('WB-06',poison=poison,passes=passes,logs=sink.records,private_hits=sink.hits([PRIVATE]))
        self.assertNotIn(PRIVATE,str(sink.records))
        self.assertEqual(current[str(poison)]['operation']['status'],'failed')
        self.assertTrue(all(current[str(r)]['operation']['status']=='completed' for r,_ in group[1:]))

    async def test_wb07_clarification_middle_lock_timeout(self):
        requests = sorted([await self.create_request(RequestStatus.NEEDS_CLARIFICATION,validated_revision=4)
                           for _ in range(3)])

        async def cleanup():
            async with self.sessions.begin() as db:
                await db.execute(delete(RequestStatusHistory).where(RequestStatusHistory.request_id.in_(requests)))
                await db.execute(delete(ServiceRequest).where(ServiceRequest.id.in_(requests)))
        self.addAsyncCleanup(cleanup)
        now = await self.db_time()
        async with self.sessions.begin() as db:
            db.add(SlaCase(request_id=requests[2],stage=SlaStage.ASSIGNMENT,state=SlaCaseState.OPEN,
                violation_reason=SlaViolationReason.NEEDS_CLARIFICATION,deadline=now-timedelta(seconds=1),
                details={'request_revision':4,'notice_count':1,'missing_fields':['city']}))
        calls, states = [], []
        original = clarification.lock_request

        async def trace(db, request):
            calls.append(request)
            try:
                return await original(db,request)
            except DBAPIError as exc:
                states.append(sqlstate(exc))
                raise

        before = {str(r):await self.committed(r) for r in requests}
        with patch.object(clarification,'lock_request',trace), logs() as sink:
            async with self.sessions.begin() as holder, bounded_tasks() as start:
                await self.lock_request_row(holder,requests[1])
                lock_pid = await pid(holder)
                task = start(single_tick(main._clarification_watcher,self.sessions))
                wait = await wait_blocked(self.sessions,lock_pid)
                await task
                failed_calls = list(calls)
                after_failure = {str(r):await self.committed(r) for r in requests}
            calls.clear()
            await single_tick(main._clarification_watcher,self.sessions)
        after_retry = {str(r):await self.committed(r) for r in requests}
        emit('WB-07',lock=wait,sqlstate=states,failed_calls=failed_calls,retry_calls=calls,
             before=before,after_failure=after_failure,after_retry=after_retry,logs=sink.records)
        self.assertEqual(states,['55P03'])
        self.assertEqual(failed_calls,requests)
        first, blocked, last = map(str, requests)
        self.assertEqual(after_failure[blocked], before[blocked])
        self.assertEqual(len(after_failure[first]['sla']), 1)
        self.assertNotEqual(after_failure[last]['sla'], before[last]['sla'])
        self.assertEqual(calls,[requests[1]])
        self.assertTrue(all(len(row['sla']) == 1 for row in after_retry.values()))
        self.assertEqual(after_retry[first], after_failure[first])
        self.assertEqual(after_retry[last], after_failure[last])
        self.assertTrue(any('clarification failed category=database' in row['message'] and
                            blocked in row['message'] for row in sink.records))
        self.assertEqual(await self.idle_transactions(), 0)

    async def add_sla_rows(self, descriptions):
        now = await self.db_time()
        requests = []
        ids = []
        for index,(stage,state,reason) in enumerate(descriptions):
            request = await self.create_request()
            requests.append(request)
            async with self.sessions.begin() as db:
                row=SlaCase(request_id=request,stage=stage,state=state,violation_reason=reason,
                            deadline=now+timedelta(seconds=index-len(descriptions)-2))
                db.add(row)
                await db.flush()
                ids.append(row.id)

        async def cleanup():
            async with self.sessions.begin() as db:
                await db.execute(delete(RequestStatusHistory).where(RequestStatusHistory.request_id.in_(requests)))
                await db.execute(delete(ServiceRequest).where(ServiceRequest.id.in_(requests)))
        self.addAsyncCleanup(cleanup)
        return ids

    async def read_sla(self, ids):
        async with self.sessions() as db:
            return [fields(await db.get(SlaCase,i),'id','stage','state','violation_reason','details','deadline') for i in ids]

    async def test_wb08_sla_batch_rollback_and_retry(self):
        ids=await self.add_sla_rows([(SlaStage.EXECUTION,SlaCaseState.OPEN,None)]*3)
        before=await self.read_sla(ids)
        updates, errors = [], []

        class FaultSession(AsyncSession):
            async def execute(db, statement, *args, **kwargs):
                if getattr(statement,'is_update',False) and statement.table.name=='sla_cases':
                    updates.append(len(updates)+1)
                    if len(updates)==2:
                        try:
                            await super().execute(text('SELECT 1 / 0'))
                        except DBAPIError as exc:
                            errors.append(sqlstate(exc))
                            raise
                return await super().execute(statement,*args,**kwargs)

        with logs() as sink:
            await single_tick(main._sla_overdue_watcher,async_sessionmaker(self.engine,class_=FaultSession))
            rolled_back=await self.read_sla(ids)
            await single_tick(main._sla_overdue_watcher,self.sessions)
        final=await self.read_sla(ids)
        emit('WB-08',before=before,failed_update_order=updates,sqlstate=errors,after_failure=rolled_back,
             after_retry=final,logs=sink.records,idle_transactions=await self.idle_transactions())
        self.assertEqual((updates,errors),([1,2,3],['22012']))
        self.assertEqual(rolled_back[1],before[1])
        self.assertEqual([r['state'] for r in rolled_back], ['violated', 'open', 'violated'])
        self.assertTrue(all(r['state']==SlaCaseState.VIOLATED for r in final))
        self.assertEqual([final[0], final[2]], [rolled_back[0], rolled_back[2]])
        self.assertTrue(any('execution_sla_overdue failed category=database' in row['message'] and
                            str(ids[1]) in row['message'] for row in sink.records))
        self.assertFalse(any('SELECT 1 / 0' in row['message'] for row in sink.records))
        self.assertEqual(await self.idle_transactions(), 0)

    async def test_sc01_04_global_scope(self):
        assignment, execution = SlaStage.ASSIGNMENT,SlaStage.EXECUTION
        opened, violated,closed,resolved = (SlaCaseState[s] for s in ('OPEN','VIOLATED','CLOSED','RESOLVED'))
        clarification_reason = SlaViolationReason.NEEDS_CLARIFICATION
        ids=await self.add_sla_rows([(execution,opened,None),(assignment,opened,clarification_reason),
            (assignment,opened,None),(execution,violated,SlaViolationReason.EXECUTION_OVERDUE),(execution,closed,None),(execution,resolved,None)])
        before=await self.read_sla(ids)
        with logs() as sink:
            await single_tick(main._sla_overdue_watcher,self.sessions)
        after=await self.read_sla(ids)
        for case,idxs in [('SC-01',[0]),('SC-02',[1]),('SC-03',[2]),('SC-04',list(range(6)))]:
            emit(case,before=[before[i] for i in idxs],after=[after[i] for i in idxs],logs=sink.records)
        self.assertEqual([r['state'] for r in after],[violated,opened,opened,violated,closed,resolved])
        self.assertEqual(after[1:],before[1:])
        self.assertEqual(after[0]['violation_reason'],SlaViolationReason.EXECUTION_OVERDUE)

    async def test_sc05_execution_assignment_linkage(self):
        request, contractors, assignment = await self.open_offer()
        await self.assignment.accept_attempt(UUID(assignment['id']),UUID(assignment['attempts'][0]['id']))
        now=await self.db_time()
        async with self.sessions.begin() as db:
            actual=await db.get(Assignment,UUID(assignment['id']))
            old=Assignment(request_id=request,request_revision=0,status=AssignmentStatus.ESCALATED,
                window_started_at=actual.window_started_at,window_expires_at=actual.window_expires_at)
            db.add(old)
            await db.flush()
            stale=await sla.start_control(db,request,SlaStage.EXECUTION,now-timedelta(seconds=1),assignment_id=old.id)
            await db.flush()
            old_id=old.id
            stale_id=stale.id
        before=await self.committed(request,contractors)
        with logs() as sink:
            await single_tick(main._sla_overdue_watcher,self.sessions)
        intermediate=await self.committed(request,contractors)
        response=await self.client.post(f'/api/v1/requests/{request}/complete')
        after=await self.committed(request,contractors)
        emit('SC-05',old_assignment=old_id,expired_sla=stale_id,before=before,after_watcher=intermediate,
             completion_http=response.status_code,after_completion=after,logs=sink.records)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual([r['state'] for r in after['sla'] if r['id']==stale_id],['violated'])
        self.assertEqual([r['state'] for r in after['sla'] if (r['details'] or {}).get('assignment_id')==assignment['id']],['resolved'])

    async def operator_case(self, request):
        response=await self.client.get('/api/v1/escalations')
        self.assertEqual(response.status_code,200,response.text)
        return [r for r in response.json()['cases'] if r['request_id']==str(request)]

    async def test_sc06_08_escalation_boundaries(self):
        from schemas.selection_contracts import EscalationEvent, EscalationReason
        request, contractors, assignment=await self.due_offer()
        actual_events=[]
        original=self.notifications.notify_escalation

        async def record(db,incoming):
            actual_events.append(incoming.model_dump(mode='json'))
            return await original(db,incoming)

        with patch.object(self.notifications,'notify_escalation',record):
            await self.assignment.process_expired_attempts()
        stored=await self.committed(request,contractors)
        real_operator=await self.operator_case(request)
        emit('SC-06',events=actual_events,stored=stored['sla'],operator=real_operator)
        self.assertEqual(actual_events[0]['assignment_id'],assignment['id'])
        self.assertIn(assignment['id'],[r['details']['assignment_id'] for r in real_operator if r['details'] and 'assignment_id' in r['details']])
        now=await self.db_time()
        nullable,_=await self.card(0)
        dto=EscalationEvent(request_id=nullable,request_revision=1,reason=EscalationReason.NO_CANDIDATES,
                            attempts_made=0,escalated_at=now)
        async with self.sessions.begin() as db:
            result=await original(db,dto)
        stored=await self.committed(nullable)
        operator=await self.operator_case(nullable)
        emit('SC-07',python_value=dto.assignment_id,json_dto=dto.model_dump(mode='json'),
             exclude_unset=dto.model_dump(mode='json',exclude_unset=True),generated_id=result.escalation_id,
             stored=stored['sla'],operator=operator,reachability='direct-service DTO; runtime producer supplies UUID')
        self.assertIsNone(dto.assignment_id)
        self.assertEqual(operator[0]['details']['assignment_id'],'None')
        rollback,_=await self.card(0)
        async with self.sessions() as db:
            result=await original(db,dto.model_copy(update={'request_id':rollback}))
            await db.flush()
            present=await db.get(SlaCase,UUID(result.escalation_id)) is not None
            await db.rollback()
        stored=await self.committed(rollback)
        operator=await self.operator_case(rollback)
        emit('SC-08',generated_id=result.escalation_id,present_in_rolled_back_transaction=present,stored=stored['sla'],operator=operator)
        self.assertTrue(present)
        self.assertEqual((stored['sla'],operator),([],[]))

    async def test_sc09_public_route_gate(self):
        from test_request_parse import ready_fields
        payload=ready_fields(location_lat=None,location_lon=None,destination_lat=None,destination_lon=None)
        created=await self.client.post('/api/v1/requests',json=payload)
        self.assertEqual(created.status_code,201,created.text)
        request=UUID(created.json()['id'])
        contractors=[]
        self.addAsyncCleanup(self.remove_fixture,[request],contractors)
        parsed=await self.client.post(f'/api/v1/requests/{request}/parse')
        self.assertEqual(parsed.status_code,200,parsed.text)
        response=await self.client.post(f'/api/v1/requests/{request}/assign')
        stored=await self.committed(request,contractors)
        emit('SC-09',http=response.status_code,body=response.json(),stored=stored)
        self.assertEqual(response.status_code,409)
        self.assertEqual(response.json()['detail']['code'],'route_geometry_required')
        self.assertIsNone(stored['operation'])

    async def test_sc10_historical_recovery_geometry(self):
        from services.dispatch_operations import has_dispatch_records
        request,contractors=await self.card(1)
        await RequestDispatchService(self.sessions,self.config).claim_dispatch(request,owner_token=uuid4())
        async with self.sessions.begin() as db:
            row=await self.lock_request_row(db,request)
            for name in ('location_lat','location_lon','destination_lat','destination_lon'):
                setattr(row,name,None)
        await self.expire_lease(request)
        before=await self.committed(request,contractors)
        worker=DispatchRecovery(self.sessions,self.config,self.assignment)
        with logs() as sink:
            await worker.run_cycle()
            after=await self.committed(request,contractors)
            await worker.run_cycle()
            next_pass=await self.committed(request,contractors)
        async with self.sessions() as db:
            has_records=await has_dispatch_records(db,request)
            unresolved=await clarification.has_unresolved_escalation(db,request)
        duplicate=await self.client.post(f'/api/v1/requests/{request}/assign')
        revision=await self.client.patch(f'/api/v1/requests/{request}',json={'expected_revision':1,'location_lat':55.1,
                'location_lon':37.2,'destination_lat':55.12,'destination_lon':37.23})
        emit('SC-10',before=before,after_recovery=after,after_second_pass=next_pass,has_dispatch_records=has_records,
             unresolved_clarification=unresolved,repeat_claim=dict(code=duplicate.status_code,body=duplicate.json()),
             revision_update=dict(code=revision.status_code,body=revision.json()),logs=sink.records)
        self.assertEqual(after,next_pass)
        self.assertEqual(duplicate.status_code,409)

    async def test_wb06_c_cancel_recovery_with_active_heartbeat(self):
        request,contractors=await self.card(1)
        self.config.DISPATCH_LEASE_SECONDS=2
        await RequestDispatchService(self.sessions,self.config).claim_dispatch(request,owner_token=uuid4())
        await self.expire_lease(request)
        before=await self.committed(request,contractors)
        seen=asyncio.Event()
        prepare=self.assignment._prepare_assignment
        previous=set(asyncio.all_tasks())

        async def hold(snapshot):
            await prepare(snapshot)
            seen.set()
            await asyncio.Event().wait()

        recovery=DispatchRecovery(self.sessions,self.config,self.assignment)
        with patch.object(self.assignment,'_prepare_assignment',hold):
            async with bounded_tasks() as start:
                task=start(recovery.run_cycle())
                await seen.wait()
                active=[t.get_coro().__qualname__ for t in asyncio.all_tasks()-previous]
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        interrupted=await self.committed(request,contractors)
        orphan=[t.get_coro().__qualname__ for t in asyncio.all_tasks()-previous]
        idle=await self.idle_transactions()
        await wait_clock(self.sessions,interrupted['operation']['lease_expires_at'])
        await recovery.run_cycle()
        after=await self.committed(request,contractors)
        emit('WB-06-C',before=before,active_tasks_at_cancel=active,interrupted=interrupted,after_retry=after,
             orphan_tasks=orphan,idle_transactions=idle)
        self.assertIn('AssignmentService._maintain_dispatch_lease',active)
        self.assertFalse(orphan or idle)
        self.assertFalse(interrupted['assignments'] or interrupted['sla'])
        self.assertEqual(after['operation']['status'],'completed')

    async def test_wb07_c_cancel_clarification_lock_wait(self):
        requests=sorted([await self.create_request(RequestStatus.NEEDS_CLARIFICATION,validated_revision=4)
                         for _ in range(2)])

        async def cleanup():
            async with self.sessions.begin() as db:
                await db.execute(delete(RequestStatusHistory).where(RequestStatusHistory.request_id.in_(requests)))
                await db.execute(delete(ServiceRequest).where(ServiceRequest.id.in_(requests)))
        self.addAsyncCleanup(cleanup)
        before={str(r):await self.committed(r) for r in requests}
        with logs() as sink:
            async with self.sessions.begin() as holder, bounded_tasks() as start:
                await self.lock_request_row(holder,requests[1])
                holder_pid=await pid(holder)
                task=start(single_tick(main._clarification_watcher,self.sessions))
                blocking=await wait_blocked(self.sessions,holder_pid)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            after={str(r):await self.committed(r) for r in requests}
        idle=await self.idle_transactions()
        emit('WB-07-C',before=before,after=after,blocking=blocking,idle_transactions=idle,logs=sink.records)
        self.assertEqual(len(after[str(requests[0])]['sla']), 1)
        self.assertEqual(after[str(requests[1])], before[str(requests[1])])
        self.assertEqual(idle,0)

    async def test_wb08_c_cancel_sla_update_lock_wait(self):
        ids=await self.add_sla_rows([(SlaStage.EXECUTION,SlaCaseState.OPEN,None)]*3)
        before=await self.read_sla(ids)
        with logs() as sink:
            async with self.sessions.begin() as holder, bounded_tasks() as start:
                await holder.get(SlaCase,ids[1],with_for_update=True)
                holder_pid=await pid(holder)
                task=start(single_tick(main._sla_overdue_watcher,self.sessions))
                blocking=await wait_blocked(self.sessions,holder_pid)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            after=await self.read_sla(ids)
        idle=await self.idle_transactions()
        emit('WB-08-C',before=before,after=after,blocking=blocking,idle_transactions=idle,logs=sink.records)
        self.assertEqual(after[0]['state'], 'violated')
        self.assertEqual(after[1:],before[1:])
        self.assertEqual(idle,0)
