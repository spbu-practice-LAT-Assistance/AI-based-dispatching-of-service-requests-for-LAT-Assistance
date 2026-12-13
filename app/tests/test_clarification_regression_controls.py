"""STAB-07A controls using the same isolated PostgreSQL fixture as the diagnostic matrix."""
import asyncio
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import func, select

import test_clarification_concurrency as concurrency
import test_clarification_lifecycle_integration as diagnostic

with diagnostic.isolated_settings():
    from models.sla_case import SlaCaseState, SlaStage, SlaViolationReason
    from schemas.selection_contracts import AssignmentConfirmedEvent
    from services import request_dispatch, sla
    from services.module5_client import Module5ClientImpl

API = diagnostic.API
SlaCase = diagnostic.SlaCase


@skipUnless(diagnostic.fixtures.DATABASE_URL, "isolated PostgreSQL required")
class ClarificationRegressionControls(diagnostic.ClarificationFixture):
    async def test_patch_without_revision_change_keeps_cycle(self):
        request_id, _ = await self.intake()
        _, old = await self.open_case(request_id)
        for payload in ({"expected_revision": 1}, {"expected_revision": 1, "operator_notes": "Учебная отметка"}):
            _, edited = await self.http("PATCH", f"{API}/{request_id}", payload=payload, expected=200)
            state = await self.state(request_id, "PATCH without revision change")
            self.assertEqual((edited["revision"], edited["validated_revision"]), (1, 1))
            self.assertEqual(state["sla_cases"], [old])

    async def test_patch_rolls_back_closure_and_card_together(self):
        request_id, _ = await self.intake()
        _, old = await self.open_case(request_id)
        before = await self.state(request_id, "before failed PATCH")

        async def fail_after_flush(db, row):
            self.assertEqual(row.revision, 2)
            await db.flush()
            closing = await db.get(SlaCase, old["id"], populate_existing=True)
            self.assertEqual(closing.state, SlaCaseState.CLOSED)
            self.assertEqual(closing.details["closure_reason"], "revision_superseded")
            raise RuntimeError("synthetic rollback after flush")

        with patch("routers.requests.flush_request", fail_after_flush):
            await self.http("PATCH", f"{API}/{request_id}", expected=500,
                            payload={"expected_revision": 1, "vehicle_category": "passenger_car"})
        after = await self.state(request_id, "after rolled-back PATCH")
        for table in ("service_requests", "sla_cases", "request_status_history"):
            self.assertEqual(before[table], after[table])

    async def test_unknown_revision_and_duplicates_require_manual_reconciliation(self):
        request_id, _ = await self.intake()
        now = await self.db_time()
        old_details = [{}, {"request_revision": "1"}, {"request_revision": True},
                       {"request_revision": 1.0}, {"request_revision": 0}]
        async with self.sessions.begin() as db:
            db.add_all(SlaCase(request_id=request_id, stage=SlaStage.ASSIGNMENT, deadline=now,
                               violation_reason=SlaViolationReason.NEEDS_CLARIFICATION, details=details)
                       for details in old_details)
        self.assertEqual(await self.watcher("overdue", now, max_notices=1), {"repeated": [], "escalated": []})
        self.assertEqual(self.actions, [])
        started = await self.watcher("pending", now)
        self.assertEqual(len(started["started"]), 1)
        self.assertEqual(len(self.actions), 1)
        async with self.sessions.begin() as db:
            db.add(SlaCase(request_id=request_id, stage=SlaStage.ASSIGNMENT,
                           deadline=now + timedelta(seconds=diagnostic.WAIT),
                           violation_reason=SlaViolationReason.NEEDS_CLARIFICATION,
                           details={"request_revision": 1}))
        now = now + timedelta(seconds=diagnostic.WAIT)
        self.assertEqual(await self.watcher("overdue", now, max_notices=1), {"repeated": [], "escalated": []})
        self.assertEqual(len(self.actions), 1)
        before = await self.state(request_id, "duplicate and unknown legacy revisions")
        self.assertFalse(before["has_dispatch_records"])
        self.assertEqual(before["existing_result"], (None, None))
        self.assertEqual(len(before["sla_cases"]), len(old_details) + 2)
        await self.repair(request_id)
        after = await self.state(request_id, "legacy revisions after PATCH/PARSE")
        unchanged = [row for row in before["sla_cases"]
                     if type(row["details"].get("request_revision")) is not int
                     or row["details"].get("request_revision") == 0]
        self.assertEqual(len(unchanged), len(old_details))
        for row in unchanged:
            self.assertIn(row, after["sla_cases"])
        self.assertEqual(sum(row["state"] == "closed" for row in after["sla_cases"]), 2)

    async def test_recognized_nonclarification_and_null_reason_remain_dispatch_evidence(self):
        for reason in (None, SlaViolationReason.NO_ROUTE):
            with self.subTest(reason=reason):
                request_id, _ = await self.intake(diagnostic.READY, status="parsed")
                now = await self.db_time()
                async with self.sessions.begin() as db:
                    db.add(SlaCase(request_id=request_id, stage=SlaStage.ASSIGNMENT,
                                   state=SlaCaseState.CLOSED, deadline=now, closed_at=now,
                                   violation_reason=reason))
                _, blocked = await self.assign(request_id, expected=409)
                self.assertEqual(blocked["detail"], "dispatch_already_started")
                result = await self.state(request_id, "historical dispatch evidence")
                self.assertTrue(result["has_dispatch_records"])
                self.assertEqual(result["existing_result"], (None, "result_ambiguous"))
                self.assertEqual(result["dispatch_operations"], [])
                await self.cleanup_rows()

    async def test_resolve_does_not_admit_unvalidated_revision(self):
        await self.add_contractor()
        request_id, _ = await self.intake()
        _, old = await self.open_case(request_id)
        await self.watcher("overdue", old["deadline"], max_notices=1)
        await self.http("PATCH", f"{API}/{request_id}", expected=200,
                        payload={"expected_revision": 1, "vehicle_category": "passenger_car"})
        await self.resolve(old["id"])
        _, blocked = await self.assign(request_id, expected=409)
        self.assertEqual(blocked["detail"], "request_not_ready")
        await self.parse(request_id, "parsed")
        status, body, state = await self.assign_and_read(request_id)
        self.assertEqual(status, 200, body)
        self.assert_durable_result(state)

    async def test_operator_resolve_and_claim_share_request_lock(self):
        for repeat in (1, 2):
            for first in ("claim", "resolve"):
                with self.subTest(first=first, repeat=repeat):
                    await self.add_contractor()
                    request_id, _ = await self.intake()
                    _, row = await self.open_case(request_id)
                    await self.watcher("overdue", row["deadline"], max_notices=1)
                    await self.repair(request_id)
                    holder_ready, release = asyncio.Event(), asyncio.Event()
                    entered = {key: asyncio.Event() for key in ("claim", "resolve")}
                    pids = {}
                    original = request_dispatch.lock_request

                    def observe(name):
                        async def lock(db, rid):
                            pids[name] = await db.scalar(select(func.pg_backend_pid()))
                            entered[name].set()
                            result = await original(db, rid)
                            if name == first:
                                holder_ready.set()
                                await release.wait()
                            return result
                        return lock

                    async def run(name):
                        if name == "claim":
                            return await self.assign(request_id)
                        return await self.http("POST", f"/api/v1/escalations/{row['id']}/resolve", expected=200)

                    second = "resolve" if first == "claim" else "claim"
                    with patch.object(request_dispatch, "lock_request", observe("claim")), \
                         patch.object(sla, "lock_request", observe("resolve")):
                        async with concurrency.bounded_tasks() as start:
                            winner = start(run(first))
                            await holder_ready.wait()
                            waiter = start(run(second))
                            await entered[second].wait()
                            self.assertNotEqual(pids[first], pids[second])
                            await concurrency.ClarificationConcurrency.wait_on_backend(self, pids[first], pids[second])
                            release.set()
                            result = {first: await winner, second: await waiter}
                    status, payload = result["claim"]
                    if first == "claim":
                        self.assertEqual((status, payload["detail"]), (409, "clarification_escalation_unresolved"))
                        await self.assign(request_id, expected=200, label="claim after operator commit")
                    else:
                        self.assertEqual(status, 200, payload)
                    state = await self.state(request_id, "committed operator and claim outcomes")
                    self.assert_durable_result(state)
                    self.assertEqual(state["sla_cases"][0]["state"], "closed")
                    await self.cleanup_rows()

    async def test_execution_controls_use_stage_reason_and_assignment_context(self):
        request_id, _ = await self.intake()
        now, old = await self.open_case(request_id)
        other_id, event_id = uuid4(), uuid4()
        event = AssignmentConfirmedEvent(assignment_id=event_id, request_id=request_id, contractor_id="synthetic",
                                         assigned_at=now, estimated_arrival_minutes=4, estimated_price=2250)
        async with self.sessions.begin() as db:
            # Backward-compatibility fixtures. The public dispatch race uses only real watcher rows.
            other = await sla.start_control(db, request_id, SlaStage.EXECUTION, now, assignment_id=other_id)
            legacy = await sla.start_control(db, request_id, SlaStage.EXECUTION, now)
            dispatch = await sla.start_control(db, request_id, SlaStage.ASSIGNMENT, now)
            for _ in range(2):
                await Module5ClientImpl().notify_assigned(db, event)
            await db.flush()
            self.assertEqual((await sla.close_control(db, request_id, now)).id, dispatch.id)
            self.assertEqual(other.state, SlaCaseState.OPEN)
            self.assertEqual(legacy.state, SlaCaseState.OPEN)
        result = await self.state(request_id, "separate live controls")
        rows = result["sla_cases"]
        self.assertIn(old, rows)
        execution = [row for row in rows if row["stage"] == "execution" and row["state"] == "open"]
        self.assertEqual(len(execution), 3)
        created, = [row for row in execution if row["details"] and row["details"].get("assignment_id") == str(event_id)]
        self.assertEqual(created["deadline"], now + timedelta(minutes=4))
        self.assertEqual(created["details"], {"assignment_id": str(event_id), "estimated_price": 2250.0})
