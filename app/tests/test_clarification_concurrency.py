"""Real PostgreSQL contention across watcher, PATCH and dispatch boundaries."""
import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from sqlalchemy import event, func, select, text

from test_clarification_lifecycle_integration import (
    ClarificationFixture, WAIT, clarification, fixtures, isolated_settings,
)

with isolated_settings():
    from services import request_dispatch



@asynccontextmanager
async def bounded_tasks():
    tasks = []

    def start(coroutine):
        task = asyncio.create_task(coroutine)
        tasks.append(task)
        return task

    try:
        async with asyncio.timeout(12):
            yield start
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class PausedRead:
    def __init__(self, source, slots):
        self.source = source
        self.observed = asyncio.Queue()
        self.gates = {slot: asyncio.Event() for slot in slots}
        self.workers = {}

    async def __call__(self, db, *args):
        rows = await self.source(db, *args)
        pid = await db.scalar(select(func.pg_backend_pid()))
        slot = self.workers[asyncio.current_task()]
        self.observed.put_nowait({
            "worker": slot, "pid": pid,
            "rows": [{"request_id": key, "hint": sorted(value) if isinstance(value, set) else value}
                     for key, value in rows.items()],
        })
        await self.gates[slot].wait()
        return rows

    def start(self, start, slot, coroutine):
        task = start(coroutine)
        self.workers[task] = slot
        return task

    async def records(self, test, count, label):
        rows = [await self.observed.get() for _ in range(count)]
        test.publish("barrier", label, rows)
        test.assertEqual(len({entry["pid"] for entry in rows}), count)
        test.assertTrue(all(len(entry["rows"]) == 1 for entry in rows), rows)
        return rows


@skipUnless(fixtures.DATABASE_URL, "isolated PostgreSQL required")
class ClarificationConcurrency(ClarificationFixture):
    @asynccontextmanager
    async def pause_selection(self, operation, slots):
        name = "_pending_requests" if operation == "pending" else "_overdue_clarifications"
        barrier = PausedRead(getattr(clarification, name), slots)
        with patch.object(clarification, name, barrier):
            async with bounded_tasks() as start:
                yield barrier, start

    async def wait_on_backend(self, blocker, blocked=None):
        async with asyncio.timeout(2), self.readers() as db:
            while True:
                # The holder must be observable in pg_blocking_pids before release.
                pids = []
                if blocked is None:
                    result = await db.execute(text(
                        "SELECT pid FROM pg_stat_activity "
                        "WHERE datname = current_database() AND :blocker = ANY(pg_blocking_pids(pid))"
                    ), {"blocker": blocker})
                    pids = list(result.scalars())
                elif blocker in await db.scalar(select(func.pg_blocking_pids(blocked))):
                    pids = [blocked]
                if pids:
                    self.publish("lock", "verified PostgreSQL lock wait", {"holder": blocker, "waiters": pids})
                    return pids
                await asyncio.sleep(0.01)

    async def race(self, operation, now, first, *, max_notices=2):
        second = "B" if first == "A" else "A"
        statements = []

        def observe(_conn, cursor, statement, _params, _context, _many):
            normalized = " ".join(statement.split())
            if normalized.startswith(("UPDATE sla_cases ", "INSERT INTO sla_cases ")):
                statements.append({"worker": asyncio.current_task().get_name(), "sql": normalized,
                                   "cursor_rowcount": cursor.rowcount})

        locked, proceed = asyncio.Event(), asyncio.Event()
        original_lock = clarification.lock_request

        async def hold_first(db, request_id):
            request = await original_lock(db, request_id)
            if asyncio.current_task().get_name() == first:
                locked.set()
                await proceed.wait()
            return request

        event.listen(self.engine.sync_engine, "after_cursor_execute", observe)
        try:
            with patch.object(clarification, "lock_request", hold_first):
                async with self.pause_selection(operation, ("A", "B")) as (barrier, start):
                    tasks = {slot: barrier.start(start, slot, self.watcher(operation, now, max_notices))
                             for slot in ("A", "B")}
                    for slot, task in tasks.items():
                        task.set_name(slot)
                    rows = await barrier.records(self, 2, operation)
                    pids = {row["worker"]: row["pid"] for row in rows}
                    barrier.gates[first].set()
                    await locked.wait()
                    barrier.gates[second].set()
                    await self.wait_on_backend(pids[first], pids[second])
                    self.assertFalse(tasks[second].done())
                    proceed.set()
                    values = {slot: await tasks[slot] for slot in (first, second)}
        finally:
            event.remove(self.engine.sync_engine, "after_cursor_execute", observe)
        self.publish("race", operation, {"write_and_commit_order": [first, second], "both_reads": rows,
                                       "worker_results": values, "statements": statements, "effective_now": now})
        return values

    async def test_cl08_concurrent_pending(self):
        for repeat in (1, 2):
            for first in ("A", "B"):
                with self.subTest(first=first, repeat=repeat):
                    request_id, _ = await self.intake()
                    now = await self.db_time()
                    before = len(self.actions)
                    results = await self.race("pending", now, first)
                    after = await self.state(request_id, "concurrent pending after commits")
                    pass_again = await self.watcher("pending", now)
                    actions = self.actions[before:]
                    self.publish("race", "pending actions from both workers", actions)
                    row, = after["sla_cases"]
                    self.assertEqual(row["state"], "open")
                    self.assertEqual(row["details"]["request_revision"], 1)
                    self.assertEqual(row["deadline"], now + timedelta(seconds=WAIT))
                    self.assertEqual(results[first]["started"], [row["id"]])
                    second = "B" if first == "A" else "A"
                    self.assertEqual(results[second]["started"], [])
                    self.assertEqual(pass_again["started"], [])
                    self.assertEqual(len(actions), 1)
                    await self.cleanup_rows()

    async def test_cl09_concurrent_overdue(self):
        for repeat in (1, 2):
            for reminder in (True, False):
                for first in ("A", "B"):
                    with self.subTest(first=first, reminder=reminder, repeat=repeat):
                        request_id, _ = await self.intake()
                        _, row = await self.open_case(request_id)
                        before = len(self.actions)
                        limit = 2 if reminder else 1
                        results = await self.race("overdue", row["deadline"], first, max_notices=limit)
                        after = await self.state(request_id, "concurrent overdue after commits")
                        actions = self.actions[before:]
                        self.publish("race", "overdue actions from both workers", actions)
                        pass_again = await self.watcher("overdue", row["deadline"], max_notices=limit)
                        self.assertEqual(pass_again, {"repeated": [], "escalated": []})
                        self.assertEqual(len(self.actions[before:]), 1)
                        persisted, = after["sla_cases"]
                        key = "repeated" if reminder else "escalated"
                        self.assertEqual(results[first][key], [row["id"]])
                        self.assertEqual(sum(len(value[key]) for value in results.values()), 1)
                        if reminder:
                            self.assertEqual(persisted["details"]["notice_count"], 2)
                            self.assertEqual(persisted["deadline"], row["deadline"] + timedelta(seconds=WAIT))
                            next_transition = await self.watcher("overdue", persisted["deadline"], max_notices=2)
                            self.assertEqual(next_transition["escalated"], [row["id"]])
                            terminal, = (await self.state(request_id, "next due transition"))["sla_cases"]
                            self.assertEqual(terminal["state"], "escalated")
                            self.assertEqual(terminal["details"]["notice_count"], 2)
                            self.assertEqual(terminal["escalated_at"], persisted["deadline"])
                        else:
                            self.assertEqual(persisted["state"], "escalated")
                            self.assertEqual(persisted["details"]["notice_count"], 1)
                            self.assertEqual(persisted["deadline"], row["deadline"])
                        await self.cleanup_rows()

    async def test_cl10_watcher_patch_and_parse(self):
        for repeat in (1, 2):
            for operation in ("pending", "overdue"):
                for first in ("watcher", "patch_parse"):
                    with self.subTest(first=first, operation=operation, repeat=repeat):
                        await self.add_contractor()
                        request_id, _ = await self.intake()
                        original_row = None
                        if operation == "overdue":
                            _, original_row = await self.open_case(request_id)
                        now = original_row["deadline"] if original_row else await self.db_time()
                        before = len(self.actions)
                        locked, proceed = asyncio.Event(), asyncio.Event()
                        original = clarification.lock_request

                        async def hold_watcher(db, rid):
                            result = await original(db, rid)
                            locked.set()
                            await proceed.wait()
                            return result

                        with patch.object(clarification, "lock_request", hold_watcher):
                            async with self.pause_selection(operation, ("watcher",)) as (barrier, start):
                                watch = barrier.start(start, "watcher", self.watcher(operation, now, max_notices=1))
                                rows = await barrier.records(self, 1, "watcher selected revision 1")
                                if first == "watcher":
                                    barrier.gates["watcher"].set()
                                    await locked.wait()
                                    repair = start(self.repair(request_id))
                                    await self.wait_on_backend(rows[0]["pid"])
                                    proceed.set()
                                    await watch
                                    await repair
                                else:
                                    await self.repair(request_id)
                                    await self.state(request_id, "PATCH/PARSE committed before watcher release")
                                    proceed.set()
                                    barrier.gates["watcher"].set()
                                    await watch
                        self.assertEqual(len(self.actions[before:]), int(first == "watcher"))
                        await self.watcher("overdue", now + timedelta(seconds=WAIT), max_notices=1)
                        after = await self.state(request_id, "overdue after current validation")
                        await self.assert_current_ready(after)
                        escalated = [row for row in after["sla_cases"] if row["state"] == "escalated"]
                        self.assertEqual(len(escalated), int(operation == "overdue" and first == "watcher"),
                                         "wrong escalation after current revision validation")
                        if original_row or first == "watcher":
                            historical, = after["sla_cases"]
                            self.assertEqual(historical["details"]["request_revision"], 1)
                            if escalated:
                                _, blocked = await self.assign(request_id, expected=409)
                                self.assertEqual(blocked["detail"], "clarification_escalation_unresolved")
                                await self.resolve(historical["id"])
                            else:
                                self.assertEqual(historical["state"], "closed")
                                self.assertEqual(historical["details"]["closure_reason"], "revision_superseded")
                        else:
                            self.assertFalse(after["sla_cases"], "watcher opened a case after r+1 validation")
                        assigned, body, state = await self.assign_and_read(request_id)
                        self.assertEqual(assigned, 200, body)
                        self.assert_durable_result(state)
                        await self.cleanup_rows()

    async def assert_current_ready(self, state):
        row, = state["service_requests"]
        self.assertEqual((row["revision"], row["validated_revision"], row["status"]), (2, 2, "parsed"))

    async def dispatch_interleaving(self, boundary, *, history=False):
        await self.add_contractor()
        request_id, _ = await self.intake()
        now = await self.db_time()
        operation = "overdue" if history else "pending"
        no_actions = {"repeated": [], "escalated": []} if history else {"started": []}
        historical = []
        if history:
            _, row = await self.open_case(request_id)
            now = row["deadline"]

        claim_pids = []
        original_lock = request_dispatch.lock_request

        async def capture_claim(db, rid):
            claim_pids.append(await db.scalar(select(func.pg_backend_pid())))
            return await original_lock(db, rid)

        async with self.pause_selection(operation, ("watcher",)) as (barrier, start):
            watch = barrier.start(start, "watcher", self.watcher(operation, now, max_notices=1))
            records = await barrier.records(self, 1, "watcher read old revision")
            with patch.object(request_dispatch, "lock_request", capture_claim):
                await self.repair(request_id)
            self.publish("barrier", "independent watcher and HTTP claim backends",
                         {"watcher_pid": records[0]["pid"], "claim_pids": claim_pids})
            self.assertTrue(claim_pids)
            self.assertNotIn(records[0]["pid"], claim_pids)
            if history:
                historical = (await self.state(request_id, "clarification history before claim"))["sla_cases"]
                previous, = historical
                self.assertEqual(previous["id"], row["id"])
                self.assertEqual(previous["state"], "closed")
            if boundary == "before_claim":
                barrier.gates["watcher"].set()
                self.assertEqual(await watch, no_actions)
                outcome, _, offer = await self.assign_and_read(request_id)
            elif boundary == "after_claim":
                entered, proceed = asyncio.Event(), asyncio.Event()
                original = self.dispatch._prepare_assignment

                async def prepare(snapshot):
                    entered.set()
                    await proceed.wait()
                    return await original(snapshot)

                with patch.object(self.dispatch, "_prepare_assignment", prepare):
                    dispatch = start(self.assign(request_id))
                    await entered.wait()
                    claimed = await self.state(request_id, "durable claim before watcher recheck and finalize")
                    self.assertEqual(claimed["dispatch_operations"][0]["status"], "running")
                    self.assertEqual(claimed["sla_cases"], historical)
                    barrier.gates["watcher"].set()
                    self.assertEqual(await watch, no_actions)
                    await self.state(request_id, "watcher rechecked before finalize")
                    proceed.set()
                    outcome, _ = await dispatch
                await self.http("GET", f"/api/v1/requests/{request_id}/assignment", label="get after finalize")
                offer = await self.state(request_id, "after contested finalize")
            else:
                outcome, _, offer = await self.assign_and_read(request_id)
                self.assertEqual(outcome, 200)
                self.assertEqual(len(offer["assignment_attempts"]), 1)
                barrier.gates["watcher"].set()
                self.assertEqual(await watch, no_actions)
                offer = await self.state(request_id, "watcher rechecked after offer before accept")

            self.assertEqual(outcome, 200, offer["dispatch_operations"])
            self.assert_durable_result(offer)
            self.assertEqual(offer["sla_cases"], historical)
            operation, = offer["dispatch_operations"]
            self.assertIsNone(operation["last_error_code"])
            _, duplicate = await self.assign(request_id, expected=409, label="duplicate claim after recheck")
            self.assertEqual(duplicate["detail"], "dispatch_already_started")
            await self.accept(offer)
            accepted = await self.state(request_id, "accepted after stale watcher recheck")
            self.assert_execution(accepted)
            self.assertEqual([row for row in accepted["sla_cases"] if row["stage"] != "execution"], historical)
            return outcome, accepted

    async def test_cl11_watcher_against_dispatch(self):
        for repeat in (1, 2):
            for history in (False, True):
                for boundary in ("before_claim", "after_claim", "after_offer"):
                    with self.subTest(boundary=boundary, history=history, repeat=repeat):
                        status, state = await self.dispatch_interleaving(boundary, history=history)
                        self.publish("dispatch", boundary, {"repeat": repeat, "history": history,
                                                            "status": status, "state": state})
                        self.assertEqual(status, 200, state["dispatch_operations"])
                        self.assertTrue(any(row["stage"] == "execution" for row in state["sla_cases"]),
                                        "accept reused OPEN clarification instead of starting execution")
                        await self.cleanup_rows()

    async def test_cl15_execution_sla_after_public_accept(self):
        _, state = await self.dispatch_interleaving("after_offer")
        self.assertEqual(state["assignments"][0]["status"], "assigned")
        self.assertEqual(state["contractors"][0]["active_requests_count"], 1)
        self.assertEqual(len(state["assignment_attempts"]), 1)
        self.assertEqual(len([row for row in state["sla_cases"] if row["stage"] == "execution"]), 1)
