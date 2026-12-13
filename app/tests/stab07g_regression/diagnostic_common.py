"""Shared bounded instrumentation for STAB-06G."""
import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import delete, func, select, text

import main
from models.contractor import ContractorOrder, ContractorRating
from models.request import ServiceRequest
from stab06c_fixtures import DiagnosticFixture, fields, logs

PRIVATE = 'WB-controlled-private-marker'


def emit(case, **evidence):
    print('STAB06G_OBSERVATION ' + json.dumps(dict(case=case, **evidence), default=str, ensure_ascii=False), flush=True)


async def wait_blocked(sessions, holder, actor=None):
    async with asyncio.timeout(5):
        while True:
            async with sessions() as reader:
                rows = (await reader.execute(text('''SELECT pid, pg_blocking_pids(pid)
                    FROM pg_stat_activity WHERE datname=current_database()
                      AND :holder = ANY(pg_blocking_pids(pid)) ORDER BY pid'''), {'holder':holder})).all()
            for pid, blockers in rows:
                if actor is None or pid == actor:
                    return dict(holder=holder, blocked=pid, blockers=blockers)
            await asyncio.sleep(.01)


async def wait_clock(sessions, boundary):
    async with asyncio.timeout(6):
        while True:
            async with sessions() as reader:
                clock = await reader.scalar(select(func.clock_timestamp()))
            if clock >= boundary:
                return clock
            await asyncio.sleep(.01)


async def pid(db):
    return await db.scalar(select(func.pg_backend_pid()))


def sqlstate(exc):
    return getattr(getattr(exc, 'orig', exc), 'sqlstate', None)


async def single_tick(worker, sessions):
    polls = 0

    class EndPass(BaseException):
        pass

    async def sleep(_):
        nonlocal polls
        polls += 1
        if polls > 1:
            raise EndPass

    with patch.object(main, 'asyncio', SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError)), \
         patch.object(main.database, 'async_session', sessions):
        try:
            await worker()
        except EndPass:
            assert polls == 2


class Fixture(DiagnosticFixture):
    async def remove_fixture(self, request_ids, contractor_ids):
        async with self.sessions.begin() as db:
            for model in (ContractorOrder, ContractorRating):
                await db.execute(delete(model).where(model.contractor_id.in_(contractor_ids)))
        await super().remove_fixture(request_ids, contractor_ids)

    async def lock_request_row(self, db, request_id):
        return await db.get(ServiceRequest, request_id, with_for_update=True)

    async def due_offer(self, *, candidates=1, window=True):
        request, contractors, assignment = await self.open_offer(candidates)
        from models.assignment import Assignment, AssignmentAttempt
        async with self.sessions.begin() as db:
            now = await db.scalar(select(func.clock_timestamp()))
            offer = await db.get(AssignmentAttempt, assignment['attempts'][0]['id'])
            offer.expires_at = now - timedelta(seconds=1)
            if window:
                row = await db.get(Assignment, assignment['id'])
                row.window_expires_at = now - timedelta(microseconds=500000)
        return request, contractors, assignment

    async def batch_snapshot(self, group):
        return {str(request): await self.committed(request, contractors) for request, contractors, _ in group}

    async def idle_transactions(self):
        async with self.sessions() as db:
            return await db.scalar(text("""SELECT count(*) FROM pg_stat_activity
              WHERE datname=current_database() AND pid<>pg_backend_pid()
                AND state LIKE 'idle in transaction%'"""))
