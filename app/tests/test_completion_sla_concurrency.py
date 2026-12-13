"""Deterministic independent PostgreSQL transactions for completion races."""
import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest import skipUnless
from uuid import UUID

from sqlalchemy import text

from completion_fixtures import CompletionFixture, TIMEOUT, fixtures


TICK = timedelta(microseconds=1)


@skipUnless(fixtures.DATABASE_URL, "isolated PostgreSQL required")
class CompletionConcurrency(CompletionFixture):
    @asynccontextmanager
    async def tasks(self):
        tasks = []

        def start(awaitable):
            task = asyncio.create_task(awaitable)
            tasks.append(task)
            return task

        try:
            async with asyncio.timeout(TIMEOUT):
                yield start
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), TIMEOUT)
            self.barriers.clear()

    async def wait_on(self, blocked_pid, holder_pid, label):
        self.assertNotEqual(blocked_pid, holder_pid, "actors must have different physical backends")
        async with self.readers() as db:
            observer_pid = await db.scalar(text("SELECT pg_backend_pid()"))
            self.assertNotIn(observer_pid, (blocked_pid, holder_pid))
            while True:
                locks = (await db.execute(text("""
                    SELECT pid, pg_blocking_pids(pid) AS blockers, wait_event_type, wait_event
                    FROM pg_stat_activity WHERE pid IN (:blocked, :holder) ORDER BY pid
                """), {"blocked": blocked_pid, "holder": holder_pid})).mappings().all()
                if any(row["pid"] == blocked_pid and holder_pid in row["blockers"] for row in locks):
                    self.publish("lock", label, {"observer_pid": observer_pid, "blocked_pid": blocked_pid,
                                                "holder_pid": holder_pid, "activity": [dict(row) for row in locks]})
                    return locks
                await asyncio.sleep(0)

    async def test_cp04_two_completions_same_assignment(self):
        contractor = await self.add_contractor()
        request_id, before = await self.accepted()
        case, = self.execution(before)
        now = case["deadline"] - TICK
        first = self.pause("first", "before-commit")
        second = self.pause("second", "service_requests:before-scalar")
        async with self.tasks() as start:
            a = start(self.complete(request_id, now, actor="first"))
            await first.reached.wait()
            b = start(self.complete(request_id, now, actor="second"))
            await second.reached.wait()
            second.resume.set()
            await self.wait_on(second.pid, first.pid, "duplicate completion waits on the request lock")
            first.resume.set()
            self.assertEqual((await a)[0], 200)
            self.assertEqual((await b)[0], 409)
        after = await self.rows(request_id, "two completions settle once")
        self.assert_completed(before, after, before["assignments"][0], contractor, now)
        self.assertEqual(len(self.rating_calls), 1)

    async def test_cp04_concurrent_different_orders(self):
        contractor = await self.add_contractor()
        first_id, before_a = await self.accepted()
        second_id, before_b = await self.accepted()
        now_a = self.execution(before_a)[0]["deadline"] - TICK
        now_b = self.execution(before_b)[0]["deadline"] - TICK
        self.assertEqual(before_b["contractors"][0]["active_requests_count"], 2)
        first = self.pause("first", "before-commit")
        second = self.pause("second", "contractors:before-scalar")
        async with self.tasks() as start:
            a = start(self.complete(first_id, now_a, actor="first"))
            await first.reached.wait()
            b = start(self.complete(second_id, now_b, actor="second"))
            await second.reached.wait()
            second.resume.set()
            await self.wait_on(second.pid, first.pid, "distinct assignments serialize on contractor")
            first.resume.set()
            self.assertEqual((await a)[0], 200)
            self.assertEqual((await b)[0], 200)
        after_a = await self.rows(first_id, "first concurrent result")
        after_b = await self.rows(second_id, "second concurrent result")
        self.assert_completed(before_a, after_a, before_a["assignments"][0], contractor, now_a)
        self.assert_completed(before_b, after_b, before_b["assignments"][0], contractor, now_b)
        self.assertEqual(len(self.rating_calls), 2)

    async def test_cp11_watcher_first_preserves_committed_transition(self):
        for repeat in range(1, 3):
            with self.subTest(repeat=repeat):
                try:
                    contractor = await self.add_contractor()
                    request_id, before = await self.accepted()
                    case, = self.execution(before)
                    now = case["deadline"] + TICK
                    completion = self.pause("complete", "sla_cases:after-select")
                    watcher = self.pause("watcher", "sla_cases:after-select")
                    async with self.tasks() as start:
                        finishing = start(self.complete(request_id, now))
                        await completion.reached.wait()
                        watching = start(self.overdue(now))
                        await watcher.reached.wait()
                        self.assertNotEqual(completion.pid, watcher.pid)
                        watcher.resume.set()
                        self.assertEqual(await watching, [case["id"]])
                        intermediate = await self.rows(request_id, "watcher committed before completion flush")
                        violated, = self.execution(intermediate)
                        self.assertEqual((violated["state"], violated["violation_reason"]),
                                         ("violated", "execution_overdue"))
                        completion.resume.set()
                        outcome, response = await finishing
                        self.assertEqual(response["detail"], "execution_sla_unavailable")
                    final = await self.rows(request_id, "after both commits")
                    self.assertEqual(outcome, 409)
                    self.assertEqual(self.persisted(final), self.persisted(intermediate))
                    self.assertEqual(self.rating_calls, [])
                    result, = self.execution(final)
                    self.assertEqual(result["violation_reason"], "execution_overdue")
                    self.assertEqual(result["state"], "violated", "stale ORM flush overwrote committed VIOLATED")
                finally:
                    await self.cleanup_rows()

    async def test_cp11_completion_first_watcher_waits_and_skips(self):
        for repeat in range(1, 3):
            with self.subTest(repeat=repeat):
                try:
                    contractor = await self.add_contractor()
                    request_id, before = await self.accepted()
                    case, = self.execution(before)
                    now = case["deadline"] + TICK
                    completion = self.pause("complete", "before-commit")
                    watcher = self.pause("watcher", "sla_cases:after-select")
                    async with self.tasks() as start:
                        finishing = start(self.complete(request_id, now))
                        await completion.reached.wait()
                        watching = start(self.overdue(now))
                        await watcher.reached.wait()
                        watcher.resume.set()
                        await self.wait_on(watcher.pid, completion.pid, "conditional watcher update waits")
                        completion.resume.set()
                        self.assertEqual((await finishing)[0], 200)
                        self.assertEqual(await watching, [])
                    final = await self.rows(request_id, "after completion and conditional watcher update")
                    self.assert_completed(before, final, before["assignments"][0], contractor, now, met=False)
                    row, = self.execution(final)
                    self.assertEqual((row["state"], row["violation_reason"], row["closed_at"]),
                                     ("resolved", None, now))
                finally:
                    await self.cleanup_rows()

    async def test_cp12_operator_first_preserves_committed_transition(self):
        for repeat in range(1, 3):
            with self.subTest(repeat=repeat):
                try:
                    contractor = await self.add_contractor()
                    request_id, before = await self.accepted()
                    case, = self.execution(before)
                    now = case["deadline"] - TICK
                    completion = self.pause("complete", "sla_cases:after-select")
                    operator = self.pause("operator", "sla_cases:before-update")
                    async with self.tasks() as start:
                        finishing = start(self.complete(request_id, now))
                        await completion.reached.wait()
                        closing = start(self.operator(case["id"]))
                        await operator.reached.wait()
                        self.assertNotEqual(completion.pid, operator.pid)
                        operator.resume.set()
                        self.assertEqual((await closing)[0], 200)
                        intermediate = await self.rows(request_id, "operator committed before completion flush")
                        prior, = self.execution(intermediate)
                        self.assertEqual(prior["state"], "closed")
                        completion.resume.set()
                        status, response = await finishing
                        self.assertEqual(response["detail"], "execution_sla_unavailable")
                    final = await self.rows(request_id, "after operator and completion commits")
                    self.assertEqual(status, 409)
                    self.assertEqual(self.persisted(final), self.persisted(intermediate))
                    self.assertEqual(self.rating_calls, [])
                    after, = self.execution(final)
                    self.assertEqual((after["state"], after["closed_at"]), ("closed", prior["closed_at"]),
                                     "stale ORM flush overwrote operator state and close time")
                finally:
                    await self.cleanup_rows()

    async def test_cp12_completion_first_operator_waits_and_conflicts(self):
        for repeat in range(1, 3):
            with self.subTest(repeat=repeat):
                try:
                    contractor = await self.add_contractor()
                    request_id, before = await self.accepted()
                    case, = self.execution(before)
                    now = case["deadline"] - TICK
                    completion = self.pause("complete", "before-commit")
                    operator = self.pause("operator", "sla_cases:before-update")
                    async with self.tasks() as start:
                        finishing = start(self.complete(request_id, now))
                        await completion.reached.wait()
                        closing = start(self.operator(case["id"]))
                        await operator.reached.wait()
                        operator.resume.set()
                        await self.wait_on(operator.pid, completion.pid, "operator conditional update waits")
                        completion.resume.set()
                        self.assertEqual((await finishing)[0], 200)
                        status, body = await closing
                        self.assertEqual((status, body["detail"]), (409, "case_already_closed"))
                    final = await self.rows(request_id, "after completion and operator conflict")
                    self.assert_completed(before, final, before["assignments"][0], contractor, now)
                    row, = self.execution(final)
                    self.assertEqual((row["state"], row["closed_at"]), ("resolved", now))
                finally:
                    await self.cleanup_rows()

    async def accept_actor(self, assignment, attempt):
        with self.acting("accept"):
            return await self.http("POST", self.accept_path(assignment, attempt), label="accept")

    async def test_cp12_controlled_legacy_lock_inversion(self):
        for accept_first in (False, True):
            for repeat in range(2):
                with self.subTest(accept_first=accept_first, repeat=repeat):
                    try:
                        await self.legacy_request_race(accept_first)
                    finally:
                        await self.cleanup_rows()

    async def legacy_request_race(self, accept_first):
        contractor = await self.add_contractor()
        request_id, current, attempt = await self.offer(revised=True)
        now = await self.db_time()
        source = {**current, "window_started_at": current["window_started_at"] - timedelta(minutes=5),
                  "completed_at": now - timedelta(minutes=5)}
        old = await self.legacy_assignment(request_id, source, contractor, revision=1)
        old_sla = await self.extra_sla(request_id, now + timedelta(minutes=1), assignment_id=old)
        before = await self.rows(request_id, "legacy assignment and current revision offer")
        self.assertEqual(before["service_requests"][0]["status"], "dispatching")
        async with self.tasks() as start:
            if accept_first:
                accept = self.pause("accept", "sla_cases:after-select")
                complete = self.pause("complete", "service_requests:before-scalar")
                accepting = start(self.accept_actor(current, attempt))
                await accept.reached.wait()
                finishing = start(self.complete(request_id, now))
                await complete.reached.wait()
                complete.resume.set()
                await self.wait_on(complete.pid, accept.pid, "completion waits on accept request lock")
                accept.resume.set()
                self.assertEqual((await accepting)[0], 200)
                self.assertEqual((await finishing)[0], 200)
            else:
                complete = self.pause("complete", "before-rollback")
                accept = self.pause("accept", "service_requests:before-scalar")
                finishing = start(self.complete(request_id, now))
                await complete.reached.wait()
                accepting = start(self.accept_actor(current, attempt))
                await accept.reached.wait()
                accept.resume.set()
                await self.wait_on(accept.pid, complete.pid, "accept waits on rejected completion request lock")
                complete.resume.set()
                status, body = await finishing
                self.assertEqual((status, body["detail"]), (409, "request_invalid_completion_status"))
                self.assertEqual((await accepting)[0], 200)
        after = await self.rows(request_id, "committed results without lock inversion")
        self.assertEqual(self.sql_errors, [])
        self.assertEqual(after["service_requests"][0]["revision"], 2)
        self.assertEqual(after["service_requests"][0]["assigned_contractor_id"], UUID(contractor))
        self.assertEqual(after["service_requests"][0]["status"], "completed" if accept_first else "assigned")
        self.assertIn(next(row for row in before["assignments"] if row["id"] == old), after["assignments"])
        self.assertIn(next(row for row in before["sla_cases"] if row["id"] == old_sla), after["sla_cases"])
        current_row, = (row for row in after["assignments"] if row["id"] == current["id"])
        self.assertEqual(current_row["status"], "completed" if accept_first else "assigned")
        self.assertEqual(len(after["contractor_orders"]), int(accept_first))

    async def test_cp12_modern_accept_and_completion_share_contractor(self):
        for accept_first in (False, True):
            for repeat in range(2):
                with self.subTest(accept_first=accept_first, repeat=repeat):
                    try:
                        await self.modern_contractor_race(accept_first)
                    finally:
                        await self.cleanup_rows()

    async def modern_contractor_race(self, accept_first):
        contractor = await self.add_contractor()
        request_id, before = await self.accepted()
        next_id, offered, attempt = await self.offer()
        now = self.execution(before)[0]["deadline"] - TICK
        async with self.tasks() as start:
            if accept_first:
                accept = self.pause("accept", "sla_cases:after-select")
                complete = self.pause("complete", "contractors:before-scalar")
                accepting = start(self.accept_actor(offered, attempt))
                await accept.reached.wait()
                finishing = start(self.complete(request_id, now))
                await complete.reached.wait()
                complete.resume.set()
                await self.wait_on(complete.pid, accept.pid, "completion waits on accept contractor lock")
                accept.resume.set()
            else:
                complete = self.pause("complete", "before-commit")
                accept = self.pause("accept", "contractors:before-scalar")
                finishing = start(self.complete(request_id, now))
                await complete.reached.wait()
                accepting = start(self.accept_actor(offered, attempt))
                await accept.reached.wait()
                accept.resume.set()
                await self.wait_on(accept.pid, complete.pid, "accept waits on completion contractor lock")
                complete.resume.set()
            self.assertEqual((await accepting)[0], 200)
            self.assertEqual((await finishing)[0], 200)
        after = await self.rows(request_id, "first order completed during concurrent accept")
        next_after = await self.rows(next_id, "second order accepted during concurrent completion")
        self.assert_completed(before, after, before["assignments"][0], contractor, now, count=1)
        self.assertEqual(next_after["assignments"][0]["status"], "assigned")
        self.assertEqual(next_after["assignment_attempts"][0]["status"], "accepted")
        self.assertEqual(self.sql_errors, [])
