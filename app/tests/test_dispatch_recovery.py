import asyncio
import uuid
from datetime import timedelta
from unittest import TestCase, skipUnless
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSessionTransaction

import test_request_processing as fixtures
from _isolated_settings import SYNTHETIC_DATABASE_URL
from config import Settings
from models.assignment import Assignment, AssignmentAttempt, AssignmentStatus, AttemptStatus, Recommendation
from models.contractor import Contractor
from models.dispatch_operation import DispatchOperation, DispatchOperationStatus as State
from models.sla_case import SlaCase, SlaStage
from routers.assignments import get_assignment_service
from schemas.selection_contracts import OfferNotification
from services.assignment_service import AssignmentService, DispatchOwnershipLost
from services.dispatch_operations import database_now, owns
from services.dispatch_recovery import DispatchRecovery
from services.request_dispatch import DispatchCode, DispatchError, RequestDispatchService
from test_request_dispatch import API, Status, checked_card


def settings(**overrides):
    return Settings(_env_file=None, DATABASE_URL=SYNTHETIC_DATABASE_URL, NLP_PROVIDER="mock", **overrides)


class DispatchBudgetTest(TestCase):
    def test_timer_options(self):
        config = settings(DISPATCH_SLA_WINDOW_SECONDS=180, DISPATCH_ATTEMPT_TIMEOUT_SECONDS=45,
                          DISPATCH_TIMEOUT_POLL_INTERVAL_SECONDS=2)
        self.assertEqual(config.SELECTION_WINDOW_TIMEOUT_SECONDS, 180)
        self.assertEqual(config.SELECTION_ATTEMPT_TIMEOUT_SECONDS, 45)
        self.assertEqual(config.DISPATCH_TIMEOUT_POLL_INTERVAL_SECONDS, 2)
        with self.assertRaises(ValidationError):
            settings(DISPATCH_TIMEOUT_POLL_INTERVAL_SECONDS=0)

    def test_default_and_shorter_cascade_budgets_are_valid(self):
        self.assertEqual(settings().dispatch_budget_seconds, 45)
        self.assertEqual(settings(SELECTION_WINDOW_TIMEOUT_SECONDS=30).dispatch_budget_seconds, 30)

    def test_reserve_cannot_exhaust_the_preparation_budget(self):
        with self.assertRaises(ValidationError):
            settings(DISPATCH_PREPARATION_SECONDS=5, DISPATCH_FINALIZATION_RESERVE_SECONDS=5)
        with self.assertRaises(ValidationError):
            settings(DISPATCH_LEASE_SECONDS=40)


@skipUnless(fixtures.DATABASE_URL, "Set LAT_PROCESSING_TEST_DATABASE_URL for isolated PostgreSQL tests")
class DispatchRecoveryPostgresTest(fixtures.RequestProcessingPostgresFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = settings()
        self.notifications = AsyncMock()
        self.assignment = AssignmentService(self.sessions, module5_client=self.notifications, app_settings=self.config)
        self.claims = RequestDispatchService(self.sessions, self.config)
        self.recovery = DispatchRecovery(self.sessions, self.config, self.assignment)
        self.enterContext(patch.dict(fixtures.app.dependency_overrides, {get_assignment_service: lambda: self.assignment}))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fixtures.app), base_url="http://synthetic",
        ))

    async def card(self, *, candidate_count=0, **overrides):
        city = f"Учебноград {uuid.uuid4().hex}"
        geometry = dict(location_lat=55.10, location_lon=37.20,
                        destination_lat=55.12, destination_lon=37.23)
        request = checked_card(**{**geometry, "city": city, **overrides})
        for field in geometry:
            request.field_sources[field] = {
                "source": "structured", "revision": request.revision, "input_path": field,
            }
        contractors = [f"CTR-{uuid.uuid4().hex}" for _ in range(candidate_count)]
        async with self.sessions.begin() as db:
            db.add(request)
            for contractor in contractors:
                db.add(Contractor(
                    id=contractor, name="Учебный эвакуатор", service_types=["towing"],
                    service_area=[city], vehicle_types=["эвакуатор"], avg_response_minutes=10,
                    latitude=55.1005, longitude=37.2005,
                    empty_profile=dict(height_m=2.6, width_m=2.2, length_m=6.0, weight_t=3.0),
                    loaded_profile=dict(height_m=3.2, width_m=2.2, length_m=6.0, weight_t=4.5),
                ))

        async def cleanup():
            async with self.sessions.begin() as db:
                for model in (Assignment, Recommendation, SlaCase, fixtures.RequestStatusHistory):
                    await db.execute(delete(model).where(model.request_id == request.id))
                await db.execute(delete(fixtures.ServiceRequest).where(fixtures.ServiceRequest.id == request.id))
                await db.execute(delete(Contractor).where(Contractor.id.in_(contractors)))

        self.addAsyncCleanup(cleanup)
        return request.id

    async def operation(self, request_id):
        async with self.sessions() as db:
            return await db.scalar(select(DispatchOperation).where(DispatchOperation.request_id == request_id))

    async def counts(self, request_id):
        async with self.sessions() as db:
            assignments = (await db.scalars(select(Assignment.id).where(Assignment.request_id == request_id))).all()
            recommendations = (await db.scalars(select(Recommendation.id).where(Recommendation.request_id == request_id))).all()
            attempts = (await db.scalars(select(AssignmentAttempt.id).where(AssignmentAttempt.assignment_id.in_(assignments)))).all()
            operations = (await db.scalars(select(DispatchOperation.id).where(DispatchOperation.request_id == request_id))).all()
        return len(operations), len(assignments), len(recommendations), len(attempts)

    async def claim(self, request_id):
        token = uuid.uuid4()
        return await self.claims.claim_dispatch(request_id, owner_token=token), token

    async def make_due(self, request_id, *, budget_expired=False):
        old = await self.operation(request_id)
        async with self.sessions.begin() as db:
            row = await db.get(DispatchOperation, old.id)
            now = await database_now(db)
            due = now - timedelta(milliseconds=10)
            if budget_expired:
                row.created_at = now - timedelta(seconds=50)
                row.deadline_at = now - timedelta(seconds=1)
                due = row.deadline_at
            if row.status == State.RUNNING:
                row.lease_expires_at = due
            else:
                row.next_attempt_at = due

    async def assert_claim_history(self, request_id, expected=1):
        request, history = await self.snapshot(request_id)
        self.assertEqual((request["revision"], request["validated_revision"]), (1, 1))
        self.assertEqual(sum(event[3] == "dispatch_started" for event in history), expected)
        return request, history

    async def test_preclaim_readiness_guards_leave_no_operation(self):
        for overrides in ({"validated_revision": 2}, {"missing_fields": ["city"]}):
            with self.subTest(overrides=overrides):
                request_id = await self.card(**overrides)
                previous = await self.snapshot(request_id)
                response = await self.client.post(f"{API}/{request_id}/assign")
                self.assertEqual((response.status_code, response.json()), (409, {"detail": "request_not_ready"}))
                self.assertEqual(await self.snapshot(request_id), previous)
                self.assertEqual(await self.counts(request_id), (0, 0, 0, 0))

    async def test_unavailable_before_claim_leaves_ready_request(self):
        request_id = await self.card()
        previous = await self.snapshot(request_id)
        with patch("services.request_dispatch.lock_request", side_effect=ConnectionError):
            response = await self.client.post(f"{API}/{request_id}/assign")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": "storage_unavailable"})
        self.assertEqual(await self.snapshot(request_id), previous)
        self.assertEqual(await self.counts(request_id), (0, 0, 0, 0))

    async def test_deferred_claim_failure_rolls_back_operation_status_and_history(self):
        request_id = await self.card()
        previous = await self.snapshot(request_id)
        async with self.commit_failure(request_id, "dispatch_started"):
            with self.assertRaises(DispatchError) as raised:
                await self.claim(request_id)
        self.assertEqual(raised.exception.code, DispatchCode.STORAGE_UNAVAILABLE)
        self.assertEqual(await self.snapshot(request_id), previous)
        self.assertEqual(await self.counts(request_id), (0, 0, 0, 0))

    async def test_crash_after_claim_recovers_same_operation_and_get_result(self):
        request_id = await self.card(candidate_count=1)
        with patch.object(self.assignment, "_run_owned_dispatch", side_effect=ConnectionError):
            with self.assertRaises(ConnectionError):
                await self.assignment.start_assignment(request_id)
        original = await self.operation(request_id)
        self.assertEqual((original.status, original.attempt_count), (State.RUNNING, 1))
        self.assertEqual(await self.counts(request_id), (1, 0, 0, 0))
        self.assertEqual((await self.client.get(f"{API}/{request_id}/assignment")).status_code, 404)
        self.assertEqual((await self.client.post(f"{API}/{request_id}/assign")).status_code, 409)
        await self.recovery.run_cycle()
        self.assertEqual((await self.operation(request_id)).owner_token, original.owner_token)
        await self.make_due(request_id)
        await self.recovery.run_cycle()
        final = await self.operation(request_id)
        self.assertEqual((final.id, final.attempt_count, final.status), (original.id, 2, State.COMPLETED))
        self.assertEqual((final.deadline_at, final.cascade_deadline_at), (original.deadline_at, original.cascade_deadline_at))
        self.assertEqual(await self.counts(request_id), (1, 1, 1, 1))
        self.assertEqual((await self.assert_claim_history(request_id))[0]["status"], Status.DISPATCHING)
        response = await self.client.get(f"{API}/{request_id}/assignment")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["window_expires_at"], original.cascade_deadline_at.isoformat().replace("+00:00", "Z"))
        self.notifications.send_offer.assert_awaited_once()

    async def test_transient_preparation_failure_schedules_retry_without_extending_window(self):
        request_id = await self.card()
        snapshot, token = await self.claim(request_id)
        first = await self.operation(request_id)
        with patch.object(self.assignment, "_prepare_assignment", side_effect=ConnectionError):
            with self.assertRaises(ConnectionError):
                await self.assignment._run_owned_dispatch(snapshot, token)
        pending = await self.operation(request_id)
        self.assertEqual((pending.status, pending.attempt_count, pending.owner_token), (State.PENDING, 1, None))
        self.assertEqual(pending.last_error_code, "temporary_preparation_error")
        self.assertGreater(pending.next_attempt_at, pending.updated_at)
        self.assertEqual(await self.counts(request_id), (1, 0, 0, 0))
        self.assertEqual((await self.client.post(f"{API}/{request_id}/assign")).status_code, 409)
        await self.make_due(request_id)
        await self.recovery.run_cycle()
        completed = await self.operation(request_id)
        self.assertEqual((completed.status, completed.attempt_count), (State.COMPLETED, 2))
        self.assertEqual((completed.deadline_at, completed.cascade_deadline_at), (first.deadline_at, first.cascade_deadline_at))
        await self.assert_claim_history(request_id)

    async def test_expired_lease_is_acquired_once_by_competing_workers(self):
        request_id = await self.card(candidate_count=1)
        snapshot, old_token = await self.claim(request_id)
        prepared = await self.assignment._prepare_assignment(snapshot)
        await self.make_due(request_id)
        entered, release = asyncio.Event(), asyncio.Event()
        service2 = AssignmentService(self.sessions, module5_client=self.notifications, app_settings=self.config)
        worker2 = DispatchRecovery(self.sessions, self.config, service2)

        async def pause(_snapshot):
            entered.set()
            await release.wait()
            return prepared

        with (
            patch.object(self.assignment, "_prepare_assignment", side_effect=pause),
            patch.object(service2, "_prepare_assignment", side_effect=pause),
        ):
            async with asyncio.timeout(6), asyncio.TaskGroup() as task_group:
                async with self.sessions.begin() as db:
                    await db.get(fixtures.ServiceRequest, request_id, with_for_update=True)
                    task_group.create_task(self.recovery.run_cycle())
                    task_group.create_task(worker2.run_cycle())
                    await self.wait_for_row_waiters(2)
                await entered.wait()
                try:
                    await service2.recover_dispatch(request_id, snapshot.revision)
                    acquired = await self.operation(request_id)
                    self.assertNotEqual(acquired.owner_token, old_token)
                    self.assertEqual(acquired.attempt_count, 2)
                    self.assertFalse(await service2._renew_dispatch_lease(snapshot, old_token))
                    self.assertIsNone(await service2._record_preparation_error(snapshot, old_token, ConnectionError()))
                    with self.assertRaises(DispatchOwnershipLost):
                        await service2._finalize_dispatch(snapshot, old_token, prepared)
                    unchanged = await self.operation(request_id)
                    self.assertEqual((unchanged.owner_token, unchanged.lease_expires_at, unchanged.status, unchanged.last_error_code),
                                     (acquired.owner_token, acquired.lease_expires_at, acquired.status, acquired.last_error_code))
                    self.assertEqual(await self.counts(request_id), (1, 0, 0, 0))
                finally:
                    release.set()
        self.assertEqual((await self.operation(request_id)).attempt_count, 2)
        self.assertEqual(await self.counts(request_id), (1, 1, 1, 1))
        self.notifications.send_offer.assert_awaited_once()

    async def test_concurrent_http_claims_have_exactly_one_winner(self):
        request_id = await self.card(candidate_count=1)
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(*args, **kwargs):
            entered.set()
            await release.wait()
            await fixtures.record_status_transition(*args, **kwargs)

        async def assign():
            return await self.client.post(f"{API}/{request_id}/assign")

        with patch("services.request_dispatch.record_status_transition", side_effect=hold):
            async with asyncio.timeout(8), asyncio.TaskGroup() as group:
                first = group.create_task(assign())
                await entered.wait()
                try:
                    second = group.create_task(assign())
                    await self.wait_for_row_waiters(1)
                finally:
                    release.set()
        self.assertEqual([first.result().status_code, second.result().status_code], [200, 409])
        self.assertEqual(second.result().json(), {"detail": "dispatch_already_started"})
        self.assertEqual(await self.counts(request_id), (1, 1, 1, 1))
        await self.assert_claim_history(request_id)
        self.notifications.send_offer.assert_awaited_once()

    async def test_failure_after_result_insert_rolls_back_and_recovery_persists_only_one_offer(self):
        request_id = await self.card(candidate_count=1)
        persist = self.assignment._persist_first_assignment

        async def fail_after_writes(*args):
            await persist(*args)
            raise ConnectionError("synthetic before commit")

        with patch.object(self.assignment, "_persist_first_assignment", side_effect=fail_after_writes):
            with self.assertRaises(ConnectionError):
                await self.assignment.start_assignment(request_id)
        self.assertEqual(await self.counts(request_id), (1, 0, 0, 0))
        self.assertEqual((await self.operation(request_id)).status, State.RUNNING)
        self.notifications.send_offer.assert_not_awaited()
        await self.make_due(request_id)
        await self.recovery.run_cycle()
        self.assertEqual(await self.counts(request_id), (1, 1, 1, 1))
        self.notifications.send_offer.assert_awaited_once()

    async def test_loss_of_http_response_after_business_commit_keeps_get_and_409(self):
        request_id = await self.card(candidate_count=1)
        with patch.object(self.assignment, "get_assignment", side_effect=ConnectionError("synthetic response failure")):
            transport = httpx.ASGITransport(app=fixtures.app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://synthetic") as client:
                self.assertEqual((await client.post(f"{API}/{request_id}/assign")).status_code, 500)
        await self.recovery.run_cycle()
        self.assertEqual((await self.operation(request_id)).status, State.COMPLETED)
        self.assertEqual(await self.counts(request_id), (1, 1, 1, 1))
        repeated = await self.client.post(f"{API}/{request_id}/assign")
        self.assertEqual((repeated.status_code, repeated.json()), (409, {"detail": "dispatch_already_started"}))
        result = await self.client.get(f"{API}/{request_id}/assignment")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(result.json()["attempts"]), 1)
        self.assertNotIn("owner_token", result.json())
        self.notifications.send_offer.assert_awaited_once()

    async def test_recovery_adopts_already_persisted_business_result(self):
        request_id = await self.card(candidate_count=1)
        snapshot, _ = await self.claim(request_id)
        prepared = await self.assignment._prepare_assignment(snapshot)
        operation = await self.operation(request_id)
        async with self.sessions.begin() as db:
            assignment, _ = await self.assignment._persist_first_assignment(db, operation, prepared, await database_now(db))
            existing_id = assignment.id
        await self.make_due(request_id)
        await self.recovery.run_cycle()
        self.assertEqual((await self.operation(request_id)).status, State.COMPLETED)
        self.assertEqual(await self.counts(request_id), (1, 1, 1, 1))
        self.assertEqual((await self.assignment.get_latest_assignment_for_request(request_id)).id, existing_id)
        self.notifications.send_offer.assert_not_awaited()

    async def test_lost_commit_ack_is_resolved_from_the_durable_result(self):
        request_id = await self.card(candidate_count=1)
        persist = self.assignment._persist_first_assignment
        exit_transaction = AsyncSessionTransaction.__aexit__
        transactions = set()
        committed_session = None

        async def lose_ack(transaction, *args):
            nonlocal committed_session
            await exit_transaction(transaction, *args)
            if transaction.session in transactions:
                transactions.remove(transaction.session)
                committed_session = transaction.session
                raise ConnectionError("synthetic after PostgreSQL commit")

        async def persist_then_lose_ack(db, *args):
            result = await persist(db, *args)
            transactions.add(db)
            return result

        with (
            patch.object(self.assignment, "_persist_first_assignment", side_effect=persist_then_lose_ack),
            patch.object(AsyncSessionTransaction, "__aexit__", new=lose_ack),
        ):
            with self.assertRaisesRegex(ConnectionError, "^synthetic after PostgreSQL commit$"):
                await self.assignment.start_assignment(request_id)
        send_offer = self.notifications.send_offer
        send_offer.assert_awaited_once()
        initial_await_count = send_offer.await_count
        initial_await_args = send_offer.await_args
        offer_session, offer = initial_await_args.args
        self.assertIsNotNone(committed_session)
        self.assertIs(offer_session, committed_session)
        self.assertIsInstance(offer, OfferNotification)
        self.assertEqual((offer.request_id, offer.attempt_order), (request_id, 1))
        self.assertEqual(await self.counts(request_id), (1, 1, 1, 1))

        await self.recovery.run_cycle()
        self.assertEqual(send_offer.await_count, initial_await_count)
        self.assertEqual(send_offer.await_args, initial_await_args)
        self.assertEqual(await self.counts(request_id), (1, 1, 1, 1))
        self.assertEqual((await self.operation(request_id)).status, State.COMPLETED)
        result = await self.client.get(f"{API}/{request_id}/assignment")
        self.assertEqual(result.status_code, 200)
        assignment = result.json()
        self.assertEqual(assignment["id"], str(offer.assignment_id))
        self.assertEqual(len(assignment["attempts"]), 1)
        attempt = assignment["attempts"][0]
        self.assertEqual((attempt["id"], attempt["contractor_id"], attempt["attempt_order"]),
                         (str(offer.attempt_id), offer.contractor_id, offer.attempt_order))

    async def test_attempt_limit_ends_request_without_new_assignment(self):
        request_id = await self.card()
        await self.claim(request_id)
        service = AssignmentService(self.sessions, app_settings=settings(DISPATCH_MAX_ATTEMPTS=1))
        await self.make_due(request_id)
        await service.recover_dispatch(request_id, 1)
        operation = await self.operation(request_id)
        self.assertEqual((operation.attempt_count, operation.status, operation.last_error_code),
                         (1, State.FAILED, "attempts_exhausted"))
        self.assertEqual((await self.assert_claim_history(request_id))[0]["status"], Status.ESCALATED)
        self.assertEqual(await self.counts(request_id), (1, 0, 0, 0))
        self.assertEqual((await self.client.get(f"{API}/{request_id}/assignment")).status_code, 404)
        await self.recovery.run_cycle()
        self.assertEqual((await self.operation(request_id)).completed_at, operation.completed_at)

    async def test_expired_original_deadline_is_terminal_even_with_attempts_left(self):
        request_id = await self.card()
        await self.claim(request_id)
        await self.make_due(request_id, budget_expired=True)
        first = await self.operation(request_id)
        await self.recovery.run_cycle()
        final = await self.operation(request_id)
        self.assertEqual((final.status, final.attempt_count, final.last_error_code), (State.FAILED, 1, "budget_exhausted"))
        self.assertEqual((final.deadline_at, final.cascade_deadline_at), (first.deadline_at, first.cascade_deadline_at))
        self.assertEqual(await self.counts(request_id), (1, 0, 0, 0))

    async def test_revision_changed_before_finalize_blocks_all_business_writes(self):
        request_id = await self.card(candidate_count=1)
        snapshot, token = await self.claim(request_id)
        prepared = await self.assignment._prepare_assignment(snapshot)
        async with self.sessions.begin() as db:
            request = await db.get(fixtures.ServiceRequest, request_id)
            request.revision += 1
        current = await self.snapshot(request_id)
        self.assertTrue(prepared.candidates)
        self.assertIsNone(await self.assignment._finalize_dispatch(snapshot, token, prepared))
        op = await self.operation(request_id)
        self.assertEqual((op.status, op.last_error_code), (State.MANUAL_REVIEW, "revision_mismatch"))
        self.assertEqual(op.request_revision, snapshot.revision)
        self.assertEqual(await self.counts(request_id), (1, 0, 0, 0))
        self.assertEqual(await self.snapshot(request_id), current)
        self.assertEqual((current[0]["revision"], current[0]["validated_revision"]),
                         (snapshot.revision + 1, snapshot.revision))
        async with self.sessions() as db:
            request = await db.get(fixtures.ServiceRequest, request_id)
            self.assertIsNone(request.assigned_contractor_id)
            self.assertIsNone(await db.scalar(select(SlaCase.id).where(SlaCase.request_id == request_id).limit(1)))
        self.notifications.send_offer.assert_not_called()
        self.notifications.notify_assigned.assert_not_called()
        self.notifications.notify_escalation.assert_not_called()

    async def test_unique_and_state_constraints_are_enforced_by_postgres(self):
        request_id = await self.card()
        await self.claim(request_id)
        first = await self.operation(request_id)
        values = {column.name: getattr(first, column.name) for column in DispatchOperation.__table__.columns if column.name != "id"}
        with self.assertRaises(IntegrityError) as duplicate:
            async with self.sessions.begin() as db:
                db.add(DispatchOperation(**values))
        self.assertIn("uq_dispatch_operations_request_revision", str(duplicate.exception.orig))
        with self.assertRaises(IntegrityError) as bad_state:
            async with self.sessions.begin() as db:
                row = await db.get(DispatchOperation, first.id)
                row.owner_token = None
        self.assertIn("ck_dispatch_operations_state", str(bad_state.exception.orig))
        self.assertEqual(await self.counts(request_id), (1, 0, 0, 0))

    async def test_lease_boundary_rejects_old_owner_and_deadline_boundary_blocks_finalization(self):
        request_id = await self.card()
        snapshot, token = await self.claim(request_id)
        operation = await self.operation(request_id)
        self.assertTrue(owns(operation, token, operation.lease_expires_at - timedelta(microseconds=1)))
        prepared = await self.assignment._prepare_assignment(snapshot)
        with patch("services.assignment_service.database_now", return_value=operation.lease_expires_at):
            self.assertFalse(await self.assignment._renew_dispatch_lease(snapshot, token))
            with self.assertRaises(DispatchOwnershipLost):
                await self.assignment._finalize_dispatch(snapshot, token, prepared)
        async with self.sessions.begin() as db:
            stored = await db.get(DispatchOperation, operation.id)
            stored.lease_expires_at = stored.deadline_at
        with patch("services.assignment_service.database_now", return_value=operation.deadline_at):
            with self.assertRaises(DispatchOwnershipLost):
                await self.assignment._finalize_dispatch(snapshot, token, prepared)
        self.assertEqual(await self.counts(request_id), (1, 0, 0, 0))

    async def test_ownership_clock_is_read_after_waiting_for_request_lock(self):
        request_id = await self.card()
        snapshot, token = await self.claim(request_id)
        operation = await self.operation(request_id)
        prepared = await self.assignment._prepare_assignment(snapshot)
        async with asyncio.timeout(8), asyncio.TaskGroup() as group:
            async with self.sessions.begin() as db:
                await db.get(fixtures.ServiceRequest, request_id, with_for_update=True)

                async def finalize():
                    with self.assertRaises(DispatchOwnershipLost):
                        await self.assignment._finalize_dispatch(snapshot, token, prepared)

                pending = group.create_task(finalize())
                await self.wait_for_row_waiters(1)
                self.assertFalse(pending.done())
                self.enterContext(patch("services.assignment_service.database_now", return_value=operation.lease_expires_at))
        self.assertEqual(await self.counts(request_id), (1, 0, 0, 0))

    async def test_current_owner_renews_lease_only_to_original_deadline(self):
        request_id = await self.card()
        snapshot, token = await self.claim(request_id)
        first = await self.operation(request_id)
        near_deadline = first.deadline_at - timedelta(milliseconds=1)
        async with self.sessions.begin() as db:
            row = await db.get(DispatchOperation, first.id)
            row.lease_expires_at = first.deadline_at
        with patch("services.assignment_service.database_now", return_value=near_deadline):
            self.assertTrue(await self.assignment._renew_dispatch_lease(snapshot, token))
        updated = await self.operation(request_id)
        self.assertEqual((updated.lease_expires_at, updated.deadline_at, updated.updated_at),
                         (first.deadline_at, first.deadline_at, near_deadline))

    async def test_cancellation_after_inserts_closes_transaction_then_recovers(self):
        request_id = await self.card(candidate_count=1)
        flushed = asyncio.Event()
        persist = self.assignment._persist_first_assignment

        async def persisted_then_wait(*args):
            await persist(*args)
            flushed.set()
            await asyncio.Event().wait()

        with patch.object(self.assignment, "_persist_first_assignment", side_effect=persisted_then_wait):
            async with asyncio.timeout(6):
                task = asyncio.create_task(self.assignment.start_assignment(request_id))
                await flushed.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(await self.counts(request_id), (1, 0, 0, 0))
        async with self.sessions.begin() as db:
            request = await db.get(fixtures.ServiceRequest, request_id, with_for_update={"nowait": True})
            self.assertEqual(request.status, Status.DISPATCHING)
        await self.make_due(request_id)
        # До нашей операции могут стоять более ранние задачи из других тестов.
        # Воркер обрабатывает очередь пакетами. Проверяем именно наш результат.
        async with asyncio.timeout(6):
            while (await self.operation(request_id)).status == State.RUNNING:
                await self.recovery.run_cycle()
        self.assertEqual(await self.counts(request_id), (1, 1, 1, 1))

    async def test_recovered_cascade_can_make_a_second_legitimate_offer(self):
        request_id = await self.card(candidate_count=2)
        await self.claim(request_id)
        await self.make_due(request_id)
        await self.recovery.run_cycle()
        assignment = await self.assignment.get_latest_assignment_for_request(request_id)
        first = assignment.attempts[0]
        changed = await self.assignment.reject_attempt(assignment.id, first.id)
        self.assertEqual([(a.attempt_order, a.status) for a in changed.attempts], [(1, AttemptStatus.REJECTED), (2, AttemptStatus.OFFERED)])
        self.assertNotEqual(changed.attempts[0].contractor_id, changed.attempts[1].contractor_id)
        self.assertEqual(await self.counts(request_id), (1, 1, 1, 2))
        self.assertEqual(self.notifications.send_offer.await_count, 2)

    async def test_operation_error_does_not_prevent_another_due_operation(self):
        broken, healthy = await self.card(), await self.card()
        for request_id in (broken, healthy):
            await self.claim(request_id)
            await self.make_due(request_id)
        prepare = self.assignment._prepare_assignment

        async def fail_one(snapshot):
            if snapshot.id == broken:
                raise ConnectionError
            return await prepare(snapshot)

        with patch.object(self.assignment, "_prepare_assignment", side_effect=fail_one):
            await self.recovery.run_cycle()
        self.assertEqual((await self.operation(broken)).status, State.PENDING)
        self.assertEqual((await self.operation(healthy)).status, State.COMPLETED)
        self.assertEqual(await self.counts(healthy), (1, 1, 0, 0))

    async def legacy(self, *, result=None, ambiguous=False, mismatched=False):
        request_id = await self.card()
        async with self.sessions.begin() as db:
            request = await db.get(fixtures.ServiceRequest, request_id, with_for_update=True)
            await fixtures.record_status_transition(db, request, Status.DISPATCHING, "dispatch_started")
            if result:
                earlier = await database_now(db) - timedelta(seconds=5)
                db.add(Assignment(
                    request_id=request_id, request_revision=1,
                    status=result, current_attempt_order=0, window_started_at=earlier,
                    window_expires_at=earlier + timedelta(seconds=240), completed_at=earlier + timedelta(seconds=1),
                ))
            if ambiguous:
                db.add(Recommendation(request_id=request_id, request_revision=1, rules_version="synthetic", candidates=[]))
            if mismatched:
                request.validated_revision = 2
        return request_id

    async def test_legacy_orphan_without_reconstructable_deadline_is_marked_once(self):
        request_id = await self.legacy()
        before = await self.snapshot(request_id)
        await self.recovery.run_cycle()
        marked = await self.operation(request_id)
        self.assertEqual((marked.status, marked.last_error_code, marked.deadline_at, marked.attempt_count),
                         (State.MANUAL_REVIEW, "legacy_deadline_unknown", None, 0))
        await self.recovery.run_cycle()
        self.assertEqual((await self.operation(request_id)).completed_at, marked.completed_at)
        self.assertEqual(await self.snapshot(request_id), before)
        self.assertEqual(await self.counts(request_id), (1, 0, 0, 0))

    async def test_legacy_adopts_unique_escalated_result_and_reconciles_request(self):
        request_id = await self.legacy(result=AssignmentStatus.ESCALATED)
        before = await self.assignment.get_latest_assignment_for_request(request_id)
        await self.recovery.run_cycle()
        self.assertEqual((await self.operation(request_id)).status, State.COMPLETED)
        request, history = await self.assert_claim_history(request_id)
        self.assertEqual(request["status"], Status.ESCALATED)
        self.assertEqual(history[-1][3], "dispatch_legacy_result_reconciled")
        self.assertEqual((await self.assignment.get_latest_assignment_for_request(request_id)).id, before.id)
        self.assertEqual(await self.counts(request_id), (1, 1, 0, 0))
        self.notifications.notify_escalation.assert_not_awaited()

    async def test_legacy_conflicting_sla_records_prevent_automatic_reconciliation(self):
        request_id = await self.legacy(result=AssignmentStatus.ESCALATED)
        async with self.sessions.begin() as db:
            db.add(SlaCase(request_id=request_id, stage=SlaStage.EXECUTION, deadline=await database_now(db)))
        before = await self.snapshot(request_id)
        await self.recovery.run_cycle()
        operation = await self.operation(request_id)
        self.assertEqual((operation.status, operation.last_error_code), (State.MANUAL_REVIEW, "legacy_result_ambiguous"))
        self.assertEqual(await self.snapshot(request_id), before)
        self.assertEqual(await self.counts(request_id), (1, 1, 0, 0))
        self.notifications.notify_escalation.assert_not_awaited()

    async def test_legacy_ambiguous_records_and_revision_are_not_replayed(self):
        for overrides, code in [({"ambiguous": True}, "legacy_result_ambiguous"), ({"mismatched": True}, "legacy_revision_mismatch")]:
            with self.subTest(code=code):
                request_id = await self.legacy(**overrides)
                before = await self.snapshot(request_id)
                await self.recovery.run_cycle()
                operation = await self.operation(request_id)
                self.assertEqual((operation.status, operation.last_error_code), (State.MANUAL_REVIEW, code))
                self.assertEqual(await self.snapshot(request_id), before)
                self.assertEqual(await self.counts(request_id), (1, 0, int(bool(overrides.get("ambiguous"))), 0))

    async def test_claim_recovery_and_stale_finalization_share_request_lock_order(self):
        request_id = await self.card(candidate_count=1)
        snapshot, token = await self.claim(request_id)
        prepared = await self.assignment._prepare_assignment(snapshot)
        await self.make_due(request_id)
        async with asyncio.timeout(8), asyncio.TaskGroup() as group:
            async with self.sessions.begin() as db:
                await db.get(fixtures.ServiceRequest, request_id, with_for_update=True)
                recovery = group.create_task(self.assignment.recover_dispatch(request_id, 1))
                retry = group.create_task(self.client.post(f"{API}/{request_id}/assign"))

                async def stale():
                    with self.assertRaises(DispatchOwnershipLost):
                        await self.assignment._finalize_dispatch(snapshot, token, prepared)

                group.create_task(stale())
                await self.wait_for_row_waiters(3)
                row = await db.get(DispatchOperation, (await self.operation(request_id)).id, with_for_update={"nowait": True})
                self.assertEqual(row.owner_token, token)
        self.assertIsNone(recovery.result())
        self.assertEqual(retry.result().status_code, 409)
        self.assertEqual(await self.counts(request_id), (1, 1, 1, 1))

    async def test_lifespan_cancels_worker_and_releases_resources(self):
        import main

        started, stopped = asyncio.Event(), asyncio.Event()

        async def running(_):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async with asyncio.timeout(6):
            with (
                patch.object(main, "settings", self.config),
                patch.object(main.database, "async_session", self.sessions),
                patch.object(main.redis_client, "connect_redis", new_callable=AsyncMock) as connect,
                patch.object(main.redis_client, "disconnect_redis", new_callable=AsyncMock) as disconnect,
                patch.object(main, "engine", new=AsyncMock()) as engine,
                patch.object(main.DispatchRecovery, "run", new=running),
            ):
                async with main.lifespan(fixtures.app):
                    await started.wait()
                self.assertTrue(stopped.is_set())
                connect.assert_awaited_once()
                disconnect.assert_awaited_once()
                engine.dispose.assert_awaited_once()
