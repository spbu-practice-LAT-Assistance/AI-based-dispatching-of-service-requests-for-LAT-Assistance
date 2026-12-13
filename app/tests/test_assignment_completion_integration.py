"""STAB-06B HTTP completion contracts, committed invariants and historical fixtures."""
from datetime import timedelta
from unittest import skipUnless
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient

from completion_fixtures import API, CompletionFixture, fixtures
from main import app
from models.assignment import Assignment
from models.contractor import Contractor
from models.request import RequestStatus, ServiceRequest
from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason


TICK = timedelta(microseconds=1)


class LostResponse(ASGITransport):
    """Discard only the already-produced response after the real ASGI exchange."""
    async def handle_async_request(self, request):
        response = await super().handle_async_request(request)
        await response.aread()
        self.discarded_status = response.status_code
        await response.aclose()
        raise ResponseLost("synthetic transport discarded the durable response")


class ResponseLost(Exception):
    pass


@skipUnless(fixtures.DATABASE_URL, "isolated PostgreSQL required")
class CompletionDiagnostics(CompletionFixture):
    async def test_cp01_capacity_and_replay(self):
        contractor = await self.add_contractor()
        request_id, before = await self.accepted()
        no_capacity = await self.rows(request_id, "before unrelated contractor insert")
        other = await self.add_contractor()
        before = await self.rows(request_id, "before completion with unrelated contractor")
        worker = {row["id"]: row for row in before["contractors"]}
        self.assertEqual(worker[contractor]["active_requests_count"], 1)
        self.assertEqual(no_capacity["contractors"][0]["active_requests_count"], 1)
        sla, = self.execution(before)
        now = sla["deadline"] - TICK
        status, _ = await self.complete(request_id, now)
        self.assertEqual(status, 200)
        after = await self.rows(request_id, "after completion")
        self.assert_completed(before, after, before["assignments"][0], contractor, now)
        self.assertEqual(next(row for row in after["contractors"] if row["id"] == other), worker[other])
        closed, = self.execution(after)
        self.assertEqual((closed["state"], closed["closed_at"]), ("resolved", now))
        self.assertEqual((await self.complete(request_id, now, actor="replay"))[0], 409)
        replay = await self.rows(request_id, "after replay")
        self.assertEqual(self.persisted(replay), self.persisted(after))
        self.assertEqual(len(self.rating_calls), 1)

    async def test_cp02_two_reservations(self):
        contractor = await self.add_contractor()
        first_id, _ = await self.accepted()
        second_id, second = await self.accepted()
        first = await self.rows(first_id, "two committed reservations")
        self.assertEqual(first["contractors"][0]["active_requests_count"], 2)
        first_sla, = self.execution(first)
        second_sla, = self.execution(second)
        self.assertNotEqual(first_sla["id"], second_sla["id"])
        first_now = first_sla["deadline"] - TICK
        self.assertEqual((await self.complete(first_id, first_now))[0], 200)
        after_first = await self.rows(first_id, "first order completed")
        second_held = await self.rows(second_id, "second reservation survives first release")
        for table in ("service_requests", "assignments", "assignment_attempts", "sla_cases", "contractor_orders"):
            self.assertEqual(second_held[table], second[table], table)
        self.assert_completed(first, after_first, first["assignments"][0], contractor, first_now, count=1)
        second_now = second_sla["deadline"] - TICK
        self.assertEqual((await self.complete(second_id, second_now, actor="second"))[0], 200)
        after_second = await self.rows(second_id, "both orders completed")
        self.assert_completed(second, after_second, second["assignments"][0], contractor, second_now)
        before_replay = await self.rows(first_id, "before replay of first order")
        self.assertEqual((await self.complete(first_id, first_now, actor="replay-first"))[0], 409)
        self.assertEqual(self.persisted(await self.rows(first_id, "after replay of first order")),
                         self.persisted(before_replay))
        self.assertEqual(self.persisted(await self.rows(second_id, "after replay, second order")),
                         self.persisted(after_second))
        self.assertEqual(len(self.rating_calls), 2)

    async def test_cp03_legacy_cannot_release_another_reservation(self):
        contractor = await self.add_contractor()
        async with self.sessions.begin() as db:
            worker = await db.get(Contractor, contractor)
            worker.max_concurrent_requests = 1
        candidate_id, offered, attempt = await self.offer()
        modern_id, modern = await self.accepted()
        historical_id = await self.historical_request(contractor)
        legacy_id = await self.legacy_assignment(historical_id, modern["assignments"][0], contractor)
        sla, = self.execution(modern)
        await self.extra_sla(historical_id, sla["deadline"], assignment_id=legacy_id)
        before = await self.rows(historical_id, "legacy without accept or reservation")
        worker, = before["contractors"]
        self.assertEqual((worker["active_requests_count"], worker["max_concurrent_requests"]), (1, 1))
        self.assertEqual(before["assignment_attempts"], [])
        now = sla["deadline"] - TICK
        self.assertEqual((await self.complete(historical_id, now, actor="legacy-complete"))[0], 200)
        completed = await self.rows(historical_id, "legacy order completion")
        self.assertEqual(completed["assignments"][0]["status"], "completed")
        untouched = await self.rows(modern_id, "modern assignment still active")
        for table in ("service_requests", "assignments", "assignment_attempts", "sla_cases", "contractor_orders"):
            self.assertEqual(untouched[table], modern[table], table)
        self.assertEqual(completed["assignments"][0]["reservation_state"], "unknown")
        self.assertEqual(untouched["assignments"][0]["reservation_state"], "reserved")
        self.assertEqual(untouched["contractors"][0]["active_requests_count"], 1)
        candidate_before = await self.rows(candidate_id, "already offered before capacity filled")
        status, body = await self.http("POST", self.accept_path(offered, attempt), label="capacity limit")
        self.assertEqual((status, body["detail"]), (409, "contractor_unavailable"))
        self.assertEqual(self.persisted(await self.rows(candidate_id, "over-capacity accept rolled back")),
                         self.persisted(candidate_before))

    async def test_cp04_zero_capacity_floor(self):
        contractor = await self.add_contractor()
        request_id = await self.historical_request(contractor)
        now = await self.db_time()
        assignment_id = await self.legacy_assignment(request_id, {
            "request_revision": 1, "window_started_at": now - timedelta(minutes=2),
            "window_expires_at": now + timedelta(minutes=2), "completed_at": now - timedelta(minutes=1),
        }, contractor)
        await self.extra_sla(request_id, now + timedelta(minutes=1), assignment_id=assignment_id)
        before = await self.rows(request_id, "controlled unreserved zero-capacity assignment")
        self.assertEqual(before["contractors"][0]["active_requests_count"], 0)
        self.assertEqual((await self.complete(request_id, now))[0], 200)
        after = await self.rows(request_id, "zero capacity after completion")
        self.assert_completed(before, after, before["assignments"][0], contractor, now)

    async def test_cp04_reserved_assignment_with_zero_count_conflicts(self):
        contractor = await self.add_contractor()
        request_id, accepted = await self.accepted()
        async with self.sessions.begin() as db:
            worker = await db.get(Contractor, contractor)
            worker.active_requests_count = 0
        before = await self.rows(request_id, "reserved assignment with inconsistent counter")
        now = self.execution(accepted)[0]["deadline"] - TICK
        status, response = await self.complete(request_id, now)
        self.assertEqual((status, response["detail"]), (409, "reservation_count_inconsistent"))
        after = await self.rows(request_id, "reservation and SLA untouched after conflict")
        self.assertEqual(self.persisted(after), self.persisted(before))
        self.assertEqual(self.rating_calls, [])

    async def test_cp04_already_released_assignment_does_not_decrement_again(self):
        contractor = await self.add_contractor()
        active, _ = await self.accepted()
        request_id = await self.historical_request(contractor)
        now = await self.db_time()
        assignment_id = await self.legacy_assignment(request_id, {
            "request_revision": 1, "window_started_at": now - timedelta(minutes=2),
            "window_expires_at": now + timedelta(minutes=2), "completed_at": now - timedelta(minutes=1),
        }, contractor)
        async with self.sessions.begin() as db:
            assignment = await db.get(Assignment, assignment_id)
            assignment.reservation_state = "released"
        await self.extra_sla(request_id, now + timedelta(minutes=1), assignment_id=assignment_id)
        before = await self.rows(request_id, "controlled already released assignment")
        untouched = await self.rows(active, "different assignment owns the reserve")
        self.assertEqual((await self.complete(request_id, now))[0], 200)
        after = await self.rows(request_id, "release proof kept after completion")
        self.assert_completed(before, after, before["assignments"][0], contractor, now, count=1)
        active_after = await self.rows(active, "unrelated active reservation remains intact")
        for table in ("assignments", "service_requests", "assignment_attempts", "sla_cases", "contractors"):
            self.assertEqual(active_after[table], untouched[table], table)

    async def deadline_case(self, offset):
        contractor = await self.add_contractor()
        request_id, before = await self.accepted()
        execution, = self.execution(before)
        now = execution["deadline"] + offset
        # Probe the same watcher predicate on the inclusive boundary. The late case
        # intentionally leaves OPEN untouched until the HTTP completion.
        if offset <= timedelta(0):
            self.assertEqual(await self.overdue(now), [])
        status, body = await self.complete(request_id, now)
        self.assertEqual(status, 200)
        met = offset <= timedelta(0)
        self.assertIs(body["deadline_met"], met)
        after = await self.rows(request_id, "after deadline-boundary completion")
        closed, = self.execution(after)
        self.assertEqual((closed["state"], closed["violation_reason"], closed["closed_at"]),
                         ("resolved", None, now))
        self.assertEqual(closed["deadline"], execution["deadline"])
        self.assert_completed(before, after, before["assignments"][0], contractor, now, met=met)
        self.assertEqual(await self.overdue(max(now, execution["deadline"]) + TICK, actor="post-completion-watcher"), [])

    async def test_cp05_before_deadline(self):
        await self.deadline_case(-TICK)

    async def test_cp06_at_deadline(self):
        await self.deadline_case(TICK * 0)

    async def test_cp07_after_deadline_open(self):
        await self.deadline_case(TICK)

    async def test_cp08_after_watcher_violation(self):
        await self.add_contractor()
        request_id, accepted = await self.accepted()
        execution, = self.execution(accepted)
        now = execution["deadline"] + TICK
        self.assertEqual(await self.overdue(now), [execution["id"]])
        before = await self.rows(request_id, "committed watcher violation")
        violated, = self.execution(before)
        self.assertEqual((violated["state"], violated["violation_reason"], violated["closed_at"]),
                         ("violated", "execution_overdue", None))
        self.assertEqual((await self.complete(request_id, now))[0], 409)
        after = await self.rows(request_id, "completion after violation")
        self.assertEqual(self.persisted(after), self.persisted(before))
        self.assertEqual(after["contractor_orders"], [])
        self.assertEqual(self.rating_calls, [])
        self.assertEqual((await self.operator(execution["id"]))[0], 200)
        closed = await self.rows(request_id, "operator closed prior violation")
        self.assertEqual(self.execution(closed)[0]["violation_reason"], "execution_overdue")
        self.assertEqual((await self.complete(request_id, now, actor="after-operator"))[0], 409)
        self.assertEqual(self.persisted(await self.rows(request_id, "no completion after administrative close")),
                         self.persisted(closed))

    async def test_cp09_after_operator_close(self):
        await self.add_contractor()
        request_id, accepted = await self.accepted()
        execution, = self.execution(accepted)
        self.assertEqual((await self.operator(execution["id"]))[0], 200)
        before = await self.rows(request_id, "administrative close before service completion")
        closed, = self.execution(before)
        self.assertEqual(closed["state"], "closed")
        self.assertIsNotNone(closed["closed_at"])
        self.assertEqual((await self.complete(request_id, execution["deadline"] - TICK))[0], 409)
        after = await self.rows(request_id, "completion after administrative close")
        self.assertEqual(self.persisted(after), self.persisted(before))
        self.assertEqual(after["contractors"][0]["active_requests_count"], 1)
        self.assertEqual(self.rating_calls, [])

    async def test_cp10_accept_with_nullable_eta(self):
        await self.add_contractor()
        request_id, before = await self.accepted(no_eta=True)
        self.assertEqual(before["contractors"][0]["active_requests_count"], 1)
        self.assertEqual((await self.complete(request_id, await self.db_time()))[0], 409)
        after = await self.rows(request_id, "after completion without ETA")
        self.assertEqual(self.persisted(after), self.persisted(before))
        self.assertEqual(after["contractor_orders"], [])
        self.assertEqual(self.rating_calls, [])

    async def test_cp13_execution_must_match_assignment(self):
        for historical_is_newest in (False, True):
            with self.subTest(historical_is_newest=historical_is_newest):
                try:
                    contractor = await self.add_contractor()
                    request_id, accepted = await self.accepted(revised=True)
                    historical_worker = await self.add_contractor()
                    current, = accepted["assignments"]
                    execution, = self.execution(accepted)
                    old_assignment = await self.legacy_assignment(
                        request_id, current, historical_worker, revision=1, status="escalated")
                    offset = TICK if historical_is_newest else -TICK
                    other_sla = await self.extra_sla(
                        request_id, execution["deadline"] - timedelta(minutes=1),
                        assignment_id=old_assignment, created_at=execution["created_at"] + offset)
                    before = await self.rows(request_id, "two identified SLA rows")
                    now = execution["deadline"] - TICK
                    status, body = await self.complete(request_id, now)
                    after = await self.rows(request_id, "SLA/assignment linkage result")
                    self.assertEqual(status, 200)
                    self.assertEqual(body["contractor_id"], contractor)
                    self.assert_completed(before, after, current, contractor, now, met=body["deadline_met"])
                    rows = {r["id"]: r for r in self.execution(after)}
                    self.publish("linkage", "closure identity", {
                        "current_assignment": current["id"], "current_sla": execution["id"],
                        "historical_assignment": old_assignment, "historical_sla": other_sla,
                        "closed_sla": [row["id"] for row in rows.values() if row["state"] == "resolved"],
                        "rating_deadline_met": body["deadline_met"],
                    })
                    self.assertEqual((rows[execution["id"]]["state"], rows[other_sla]["state"]),
                                     ("resolved", "open"), "completion closed the SLA of another assignment")
                    self.assertTrue(body["deadline_met"])
                    self.assertIn(next(row for row in before["assignments"] if row["id"] == old_assignment),
                                  after["assignments"])
                    self.assertIn(next(row for row in before["sla_cases"] if row["id"] == other_sla),
                                  after["sla_cases"])
                    self.assertIn(next(row for row in before["contractors"] if row["id"] == historical_worker),
                                  after["contractors"])
                finally:
                    await self.cleanup_rows()

    async def test_cp14_legacy_sla_lookup(self):
        variants = ("only-legacy", "exact-and-legacy", "ambiguous-legacy", "clarification",
                    "duplicate-exact", "foreign-only", "terminal-exact-and-legacy")
        for variant in variants:
            with self.subTest(variant=variant):
                try:
                    contractor = await self.add_contractor()
                    request_id, accepted = await self.accepted()
                    assignment, = accepted["assignments"]
                    current, = self.execution(accepted)
                    if variant in ("only-legacy", "ambiguous-legacy", "foreign-only",
                                   "terminal-exact-and-legacy"):
                        async with self.sessions.begin() as db:
                            row = await db.get(SlaCase, current["id"])
                            if variant == "terminal-exact-and-legacy":
                                row.state = SlaCaseState.CLOSED
                                row.closed_at = current["deadline"] - TICK
                            elif variant == "foreign-only":
                                row.details = {"assignment_id": str(uuid4())}
                            else:
                                row.details = {}
                    fields = {}
                    if variant == "clarification":
                        fields = {"stage": SlaStage.ASSIGNMENT,
                                  "violation_reason": SlaViolationReason.NEEDS_CLARIFICATION,
                                  "details": {"request_revision": 1, "notice_count": 1}}
                    elif variant == "duplicate-exact":
                        fields = {"assignment_id": assignment["id"]}
                    extra = None
                    if variant not in ("only-legacy", "foreign-only"):
                        extra = await self.extra_sla(request_id, current["deadline"] - timedelta(minutes=1),
                                                     created_at=current["created_at"] + TICK, **fields)
                    before = await self.rows(request_id, variant + " before")
                    now = current["deadline"] - TICK
                    status, body = await self.complete(request_id, now, actor=variant)
                    after = await self.rows(request_id, variant + " after")
                    if variant in ("exact-and-legacy", "clarification"):
                        self.assertEqual(status, 200)
                        self.assertIs(body["deadline_met"], True)
                        self.assert_completed(before, after, assignment, contractor, now)
                        self.assertEqual([row["id"] for row in self.execution(after)
                                          if row["state"] == "resolved"], [current["id"]])
                        self.assertIn(next(row for row in before["sla_cases"] if row["id"] == extra),
                                      after["sla_cases"])
                    else:
                        self.assertEqual((status, body["detail"]), (409, "execution_sla_unavailable"))
                        self.assertEqual(self.persisted(after), self.persisted(before))
                finally:
                    await self.cleanup_rows()

    async def test_cp15_historical_request_mismatch(self):
        cases = {
            "old-revision": "assignment_invalid_completion_context",
            "escalated": "request_invalid_completion_status",
            "dispatching": "request_invalid_completion_status",
            "two-assigned": "assignment_contractor_mismatch",
            "other-request-contractor": "assignment_contractor_mismatch",
        }
        for variant, expected in cases.items():
            with self.subTest(variant=variant):
                try:
                    contractor = await self.add_contractor()
                    request_id, accepted = await self.accepted()
                    current, = accepted["assignments"]
                    execution, = self.execution(accepted)
                    other = await self.add_contractor() if variant in ("two-assigned", "other-request-contractor") else None
                    async with self.sessions.begin() as db:
                        row = await db.get(ServiceRequest, request_id)
                        if variant in ("old-revision", "two-assigned"):
                            row.revision = row.validated_revision = 2
                        if variant in ("escalated", "dispatching"):
                            row.status = RequestStatus(variant)
                        if variant == "other-request-contractor":
                            row.assigned_contractor_id = UUID(other)
                    if variant == "two-assigned":
                        source = {**current, "window_started_at": current["window_started_at"] + TICK}
                        await self.legacy_assignment(request_id, source, other, revision=2)
                    before = await self.rows(request_id, "controlled historical " + variant)
                    now = execution["deadline"] - TICK
                    result, body = await self.complete(request_id, now, actor=variant)
                    after = await self.rows(request_id, "completion with " + variant)
                    self.assertEqual((result, body["detail"]), (409, expected))
                    self.assertEqual(self.persisted(after), self.persisted(before))
                    self.assertEqual(self.rating_calls, [])
                finally:
                    await self.cleanup_rows()

    async def test_cp16_atomic_rollback_at_each_boundary(self):
        contractor = await self.add_contractor()
        request_id, accepted = await self.accepted()
        execution, = self.execution(accepted)
        now = execution["deadline"] - TICK
        boundaries = ("assignments:before-select", "assignment-reservation-write", "contractors:before-update",
                      "contractors:after-update", "order-insert", "rating-write", "before-commit")
        for boundary in boundaries:
            with self.subTest(boundary=boundary):
                self.fault = ("faulted-completion", boundary)
                try:
                    self.assertEqual((await self.complete(request_id, now, actor="faulted-completion"))[0], 500)
                    self.assertIn(self.fault, self.faults_reached)
                    current = await self.rows(request_id, "rollback after " + boundary)
                    self.assertEqual(self.persisted(current), self.persisted(accepted))
                finally:
                    self.fault = None
        self.assertEqual((await self.complete(request_id, now, actor="clean-retry"))[0], 200)
        after = await self.rows(request_id, "one durable result after fault retries")
        self.assert_completed(accepted, after, accepted["assignments"][0], contractor, now)
        next_id, next_before = await self.accepted()
        next_now = self.execution(next_before)[0]["deadline"] - TICK
        self.fault = ("existing-rating-fault", "rating-write")
        try:
            self.assertEqual((await self.complete(next_id, next_now, actor="existing-rating-fault"))[0], 500)
            self.assertIn(self.fault, self.faults_reached)
            self.assertEqual(self.persisted(await self.rows(next_id, "existing rating update rolled back")),
                             self.persisted(next_before))
        finally:
            self.fault = None
        self.assertEqual((await self.complete(next_id, next_now, actor="retry-existing-rating"))[0], 200)
        self.assert_completed(next_before, await self.rows(next_id, "successful rating update"),
                              next_before["assignments"][0], contractor, next_now)

    async def test_cp16_accept_rolls_back_reservation_and_count(self):
        contractor = await self.add_contractor()
        request_id, offered, attempt = await self.offer()
        before = await self.rows(request_id, "before accept transaction failure")
        self.assertEqual(before["assignments"][0]["reservation_state"], "unknown")
        self.fault = ("accept-fault", "sla_cases:after-select")
        try:
            with self.acting("accept-fault"):
                self.assertEqual((await self.http("POST", self.accept_path(offered, attempt)))[0], 500)
            self.assertIn(self.fault, self.faults_reached)
        finally:
            self.fault = None
        self.assertEqual(self.persisted(await self.rows(request_id, "accept rolled back")), self.persisted(before))
        await self.http("POST", self.accept_path(offered, attempt), expected=200)
        after = await self.rows(request_id, "one reservation committed after retry")
        self.assertEqual(after["assignments"][0]["reservation_state"], "reserved")
        self.assertEqual(after["contractors"][0]["active_requests_count"], 1)
        self.assertEqual(after["contractors"][0]["id"], contractor)

    async def test_cp17_response_loss_after_commit(self):
        contractor = await self.add_contractor()
        request_id, accepted = await self.accepted()
        execution, = self.execution(accepted)
        now = execution["deadline"] - TICK
        transport = LostResponse(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://synthetic") as client:
            with self.completion_at("lost-response", now), self.assertRaises(ResponseLost):
                await client.post(f"{API}/{request_id}/complete")
        self.assertEqual(transport.discarded_status, 200)
        self.publish("http", "response discarded by transport after ASGI", 200)
        durable = await self.rows(request_id, "durable completion after lost response")
        self.assert_completed(accepted, durable, accepted["assignments"][0], contractor, now)
        self.assertEqual((await self.complete(request_id, now, actor="replay"))[0], 409)
        status, read = await self.http("GET", f"{API}/{request_id}", expected=200, label="recovery read")
        self.assertEqual(read["status"], "completed")
        self.assertEqual(self.persisted(await self.rows(request_id, "after replay and read")), self.persisted(durable))
        self.assertEqual(len(self.rating_calls), 1)
