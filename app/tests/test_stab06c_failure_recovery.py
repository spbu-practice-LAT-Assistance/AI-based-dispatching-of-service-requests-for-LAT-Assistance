"""Transactional failure observations against the admitted PostgreSQL contour."""
from datetime import timedelta
import uuid
from unittest.mock import patch

from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSessionTransaction

import stab06c_fixtures as fx
from models.assignment import Assignment, AssignmentAttempt, Recommendation
from models.dispatch_operation import DispatchFailureCode, DispatchOperation
from services import sla
from services.routing import RoutingService
from services.selection_contracts import NotificationServiceError, NotificationStage


class FailureRecovery(fx.DiagnosticFixture):
    async def failure_at_offer(self, boundary):
        request_id, contractors = await self.card()
        original_offer = self.notifications.send_offer
        original_route = RoutingService.plan_for_dispatch
        routes, offers, durable_at_offer, assignments = [], [], [], set()

        async def route(service, *args, **kwargs):
            plan = await original_route(service, *args, **kwargs)
            routes.append(plan.model_dump(mode="json"))
            return plan

        async def send(db, event):
            offers.append(dict(order=event.attempt_order, eta=event.eta_to_pickup_seconds,
                               assignment_id=event.assignment_id, request_id=event.request_id))
            durable_at_offer.append(await self.committed(request_id, contractors))
            inside = {
                "assignments": await db.scalar(select(func.count()).select_from(Assignment).where(
                    Assignment.request_id == request_id)),
                "assignment_attempts": await db.scalar(select(func.count()).select_from(AssignmentAttempt)
                    .join(Assignment).where(Assignment.request_id == request_id)),
                "recommendations": await db.scalar(select(func.count()).select_from(Recommendation).where(
                    Recommendation.request_id == request_id)),
            }
            offers[-1]["flushed_rows"] = inside
            if boundary == "pre_action":
                raise NotificationServiceError(NotificationStage.SEND_OFFER)
            result = await original_offer(db, event)
            offers[-1]["delivery"] = result.model_dump(mode="json")
            assignments.add(db)
            return result

        original_exit = AsyncSessionTransaction.__aexit__

        async def exit_transaction(transaction, exc_type, exc, tb):
            if boundary == "before_commit" and transaction.session in assignments and exc is None:
                failure = NotificationServiceError(NotificationStage.SEND_OFFER)
                await original_exit(transaction, type(failure), failure, failure.__traceback__)
                raise failure
            return await original_exit(transaction, exc_type, exc, tb)

        with fx.logs() as sink, patch.object(self.notifications, "send_offer", side_effect=send), patch.object(
            RoutingService, "plan_for_dispatch", new=route
        ), patch.object(AsyncSessionTransaction, "__aexit__", new=exit_transaction):
            if boundary == "result_construction":
                with patch("services.module5_client.OfferDeliveryResult",
                           side_effect=NotificationServiceError(NotificationStage.SEND_OFFER)):
                    http = await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
            else:
                http = await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
        state = await self.committed(request_id, contractors)
        action_logs = [row["message"] for row in sink.records if row["logger"] == "services.module5_client"]
        self.observe("FR-01", boundary=boundary, http=[http.status_code, http.text], committed=state,
                     committed_in_offer=durable_at_offer, offers=offers, local_actions=action_logs, routing=routes,
                     transition_logs=[row["message"] for row in sink.records if row["logger"] == "services.dispatch_operations"])
        self.assertEqual(http.status_code, 500)
        self.assert_claim_only(state)
        expected = DispatchFailureCode.FINALIZE_COMMIT if boundary == "before_commit" else DispatchFailureCode.SEND_OFFER
        before, = durable_at_offer
        self.assertIsNone(before["operation"]["last_failure_code"])
        self.assertEqual(state, before | {"operation": before["operation"] | {"last_failure_code": expected}})
        self.assertEqual(offers[0]["flushed_rows"], {"assignments": 1, "assignment_attempts": 1, "recommendations": 1})
        self.assertGreater(offers[0]["eta"], 0)
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0]["status"], "ok")
        self.assertGreater(routes[0]["approach"]["distance_meters"], 0)
        self.assertGreater(routes[0]["tow"]["distance_meters"], 0)
        self.assertEqual(len(action_logs), int(boundary != "pre_action"))
        self.assertTrue(all("persistence=pending_commit" in message for message in action_logs))
        transitions = [row["message"] for row in sink.records if row["logger"] == "services.dispatch_operations"]
        self.assertFalse(any("transition=completed " in message for message in transitions))
        self.assertEqual(any("transition=completion_prepared " in message for message in transitions),
                         boundary == "before_commit")

    async def test_fr01_before_offer(self):
        await self.failure_at_offer("pre_action")

    async def test_fr01_inside_offer_after_local_log(self):
        await self.failure_at_offer("result_construction")

    async def test_fr01_after_flush_before_commit(self):
        await self.failure_at_offer("before_commit")

    async def test_fr02_transient_recovery(self):
        request_id, contractors = await self.card()
        original_prepare = self.assignment._prepare_assignment
        original_offer = self.notifications.send_offer
        snapshots, action_attempts = [], []

        async def prepare(snapshot):
            snapshots.append(snapshot)
            return await original_prepare(snapshot)

        async def transient(db, event):
            state = await self.committed(request_id, contractors)
            action_attempts.append(state["operation"]["owner_token"])
            if len(action_attempts) == 1:
                raise NotificationServiceError(NotificationStage.SEND_OFFER)
            return await original_offer(db, event)

        with patch.object(self.assignment, "_prepare_assignment", side_effect=prepare), patch.object(
            self.notifications, "send_offer", side_effect=transient
        ), fx.logs() as sink:
            http = await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
            failed = await self.committed(request_id, contractors)
            await self.assignment.recover_dispatch(request_id, failed["request"]["revision"])
            early = await self.committed(request_id, contractors)
            self.assertEqual(len(action_attempts), 1)
            await self.expire_lease(request_id)
            await self.run_recovery(request_id)
            recovered = await self.committed(request_id, contractors)
            await self.run_recovery(request_id)
        replay = await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
        get = await self.client.get(f"{fx.REQUESTS}/{request_id}/assignment")
        action_logs = [row["message"] for row in sink.records if row["logger"] == "services.module5_client"]
        self.observe("FR-02", failed=failed, early=early, recovered=recovered, owner_tokens=action_attempts,
                     snapshot_unchanged=len(snapshots) == 2 and snapshots[0] == snapshots[1],
                     revisions=[s.revision for s in snapshots], http=[http.status_code, get.status_code, replay.status_code],
                     replay_body=replay.json(), get_assignment_id=get.json().get("id"), local_actions=action_logs)
        self.assertEqual((http.status_code, get.status_code, replay.status_code), (500, 200, 409))
        self.assert_claim_only(failed)
        self.assertEqual(failed, early)
        self.assertEqual(failed["operation"]["last_failure_code"], DispatchFailureCode.SEND_OFFER)
        self.assertIsNone(failed["operation"]["last_error_code"])
        self.assertEqual(snapshots[0], snapshots[1])
        self.assertEqual(len(set(action_attempts)), 2)
        self.assertEqual(len(action_logs), 1)
        self.assertEqual(recovered["operation"]["status"], "completed")
        self.assertIsNone(recovered["operation"]["last_failure_code"])
        self.assertEqual(recovered["operation"]["attempt_count"], 2)
        self.assertIsNone(recovered["operation"]["owner_token"])
        self.assertEqual(recovered["history"], failed["history"])
        for table in ("assignments", "attempts", "recommendations"):
            self.assertEqual(len(recovered[table]), 1)

    async def test_fr04_accept_failure_rolls_back_sla_and_reservation(self):
        from services import sla

        request_id, contractors, assignment = await self.open_offer()
        original = sla.start_control
        url = self.transition_url(assignment, "accept")
        checkpoints = []

        async def fail_after_sla(db, *args, **kwargs):
            case = await original(db, *args, **kwargs)
            await db.flush()
            checkpoints.append(dict(id=case.id, state=case.state, stage=case.stage))
            raise ValueError("synthetic_execution_failure")

        before = await self.committed(request_id, contractors)
        with patch.object(sla, "start_control", side_effect=fail_after_sla):
            failed = await self.client.post(url)
        rolled_back = await self.committed(request_id, contractors)
        retried = await self.client.post(url)
        committed = await self.committed(request_id, contractors)
        self.observe("FR-04", http=[failed.status_code, retried.status_code], before=before,
                     rolled_back=rolled_back, flushed_sla=checkpoints, committed=committed)
        self.assertEqual((failed.status_code, retried.status_code), (500, 200))
        self.assertEqual((before["assignments"][0]["reservation_state"], before["capacity"][contractors[0]]),
                         ("unknown", 0))
        self.assertEqual(before["sla"], [])
        self.assertEqual(before, rolled_back)
        self.assertEqual((committed["assignments"][0]["reservation_state"], committed["capacity"][contractors[0]]),
                         ("reserved", 1))
        self.assertEqual(committed["attempts"][0]["status"], "accepted")
        self.assertEqual([(row["stage"], row["state"]) for row in committed["sla"]], [("execution", "open")])
        self.assertEqual(committed["sla"][0]["details"]["assignment_id"], assignment["id"])

    async def fail_cascade(self, case, action):
        from services import sla

        candidates = 1 if action == "window" else 2
        request_id, contractors, assignment = await self.open_offer(candidates)
        before = await self.committed(request_id, contractors)
        now = await self.db_time()
        if action == "attempt":
            now = before["attempts"][0]["expires_at"] + timedelta(milliseconds=1)
        if action == "window":
            now = before["assignments"][0]["window_expires_at"] + timedelta(milliseconds=1)

        calls = []
        original_offer = self.notifications.send_offer
        original_register = sla.register_escalation
        fail = True

        async def next_offer(db, event):
            calls.append(dict(action="offer", order=event.attempt_order, contractor_id=event.contractor_id))
            result = await original_offer(db, event)
            if fail:
                raise NotificationServiceError(NotificationStage.SEND_OFFER)
            return result

        async def register(db, *args, **kwargs):
            row = await original_register(db, *args, **kwargs)
            calls.append(dict(action="register_escalation", reason=row.violation_reason, request_id=row.request_id))
            if fail:
                raise ValueError("synthetic_window_escalation_failure")
            return row

        url = self.transition_url(assignment, "reject") if action == "reject" else fx.TIMEOUTS
        with self.scope_timeouts(request_id), patch(
            "services.assignment_service._utc_now", side_effect=lambda value=None: value or now
        ), patch.object(
            self.notifications, "send_offer", side_effect=next_offer
        ), patch.object(sla, "register_escalation", side_effect=register), fx.logs() as sink:
            failed = await self.client.post(url)
            rolled_back = await self.committed(request_id, contractors)
            fail = False
            retried = await self.client.post(url)
        committed = await self.committed(request_id, contractors)
        self.observe(case, action=action, controlled_time=now, http=[failed.status_code, retried.status_code],
                     before=before, rolled_back=rolled_back, committed=committed, calls=calls,
                     local_actions=[row["message"] for row in sink.records if row["logger"] == "services.module5_client"])
        self.assertEqual((failed.status_code, retried.status_code), (500, 200))
        self.assertEqual(before, rolled_back)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertTrue(all(count == 0 for count in committed["capacity"].values()))
        self.assertEqual(committed["assignments"][0]["reservation_state"], "unknown")
        if action == "window":
            self.assertEqual([row["violation_reason"] for row in committed["sla"]], ["sla_window_expired"])
            self.assertEqual(committed["request"]["status"], "escalated")
        else:
            statuses = ["rejected" if action == "reject" else "timeout", "offered"]
            self.assertEqual([row["status"] for row in committed["attempts"]], statuses)
            self.assertNotEqual(committed["attempts"][0]["contractor_id"], committed["attempts"][1]["contractor_id"])
            self.assertEqual(committed["sla"], [])
            self.assertEqual(committed["request"]["status"], "dispatching")

    async def test_fr05_reject_and_next_offer(self):
        await self.fail_cascade("FR-05", "reject")

    async def test_fr06_attempt_timeout_and_next_offer(self):
        await self.fail_cascade("FR-06", "attempt")

    async def test_fr07_window_timeout_and_escalation(self):
        await self.fail_cascade("FR-07", "window")

    async def test_fr08_commit_error_rolls_back_accept(self):
        request_id, contractors, assignment = await self.open_offer()
        before = await self.committed(request_id, contractors)
        accept_url = self.transition_url(assignment, "accept")
        with fx.logs() as sink:
            async with self.commit_failure(request_id, "contractor_accepted"):
                failed = await self.client.post(accept_url)
        rolled_back = await self.committed(request_id, contractors)
        retried = await self.client.post(accept_url)
        result = await self.committed(request_id, contractors)
        self.observe("FR-08A", boundary="real deferred PostgreSQL constraint at COMMIT",
                     http=[failed.status_code, failed.text, retried.status_code], before=before, rolled_back=rolled_back,
                     committed=result, logs=[row["message"] for row in sink.records])
        self.assertEqual((failed.status_code, retried.status_code), (500, 200))
        self.assertEqual(before, rolled_back)
        self.assertEqual(result["capacity"][contractors[0]], 1)
        self.assertEqual(len(result["sla"]), 1)

    async def committed_despite_loss(self, boundary):
        request_id, contractors = await self.card()
        original_persist = self.assignment._persist_first_assignment
        original_exit = AsyncSessionTransaction.__aexit__
        original_get = self.assignment.get_assignment
        transactions, checkpoints = set(), []

        async def persist(db, *args):
            result = await original_persist(db, *args)
            transactions.add(db)
            return result

        async def exit_transaction(transaction, *args):
            await original_exit(transaction, *args)
            if boundary == "commit_ack" and transaction.session in transactions:
                transactions.remove(transaction.session)
                checkpoints.append("postgres_commit_returned")
                raise ConnectionError("synthetic_commit_ack_lost")

        async def fail_response(assignment_id):
            checkpoints.append(str(assignment_id))
            raise ConnectionError("synthetic_result_read_before_http_response")

        with fx.logs() as sink:
            with patch.object(self.assignment, "_persist_first_assignment", side_effect=persist), patch.object(
                AsyncSessionTransaction, "__aexit__", new=exit_transaction
            ), patch.object(self.assignment, "get_assignment",
                            side_effect=fail_response if boundary == "http_ack" else original_get):
                http = await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
            result = await self.committed(request_id, contractors)
            await self.run_recovery(request_id)
            replay = await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
            get = await self.client.get(f"{fx.REQUESTS}/{request_id}/assignment")
        after = await self.committed(request_id, contractors)
        action_logs = [row["message"] for row in sink.records if row["logger"] == "services.module5_client"]
        self.observe("FR-08B" if boundary == "commit_ack" else "FR-08C", boundary=boundary, checkpoints=checkpoints,
                     committed=result, after=after, http=[http.status_code, get.status_code, replay.status_code],
                     get_assignment_id=get.json().get("id"), local_actions=action_logs)
        self.assertEqual((http.status_code, get.status_code, replay.status_code), (500, 200, 409))
        self.assertEqual(result["operation"]["status"], "completed")
        self.assertIsNone(result["operation"]["last_failure_code"])
        self.assertEqual(result, after)
        self.assertEqual(len(checkpoints), 1)
        self.assertEqual(len(action_logs), 1)
        for table in ("assignments", "attempts", "recommendations"):
            self.assertEqual(len(result[table]), 1)

    async def test_fr08_lost_commit_ack(self):
        await self.committed_despite_loss("commit_ack")

    async def test_fr08_lost_http_response(self):
        await self.committed_despite_loss("http_ack")


    async def test_fr07_batch_stops_after_first_failed_escalation(self):
        from services import sla

        first, _, _ = await self.open_offer()
        second, _, _ = await self.open_offer()
        ids = (first, second)
        before = {item: await self.committed(item) for item in ids}
        now = max(row["assignments"][0]["window_expires_at"] for row in before.values())
        original = sla.register_escalation
        calls = []

        async def fail_first(db, *args, **kwargs):
            row = await original(db, *args, **kwargs)
            calls.append(row.request_id)
            if len(calls) == 1:
                raise RuntimeError("synthetic_timeout_batch_first_failure")
            return row

        with self.scope_timeouts(*ids), patch(
            "services.assignment_service._utc_now", return_value=now
        ), patch.object(
            sla, "register_escalation", side_effect=fail_first
        ):
            failed = await self.client.post(fx.TIMEOUTS)
            intermediate = {item: await self.committed(item) for item in ids}
            retried = await self.client.post(fx.TIMEOUTS)
        after = {item: await self.committed(item) for item in ids}
        self.observe("FR-07/D24", http=[failed.status_code, retried.status_code], calls=calls,
                     before=list(before.values()), intermediate=list(intermediate.values()), after=list(after.values()))
        self.assertEqual((failed.status_code, retried.status_code), (500, 200))
        self.assertEqual(intermediate, before)
        self.assertEqual(len(calls), 3)
        self.assertEqual(set(calls[1:]), set(ids))
        self.assertTrue(all(row["request"]["status"] == "escalated" and len(row["sla"]) == 1
                            for row in after.values()))


    async def test_finalize_database_fault_and_real_commit_rollback_use_distinct_codes(self):
        request_id, contractors = await self.card()
        original_persist = self.assignment._persist_first_assignment

        async def fail_after_business_flush(db, *args):
            await original_persist(db, *args)
            await db.execute(text("SELECT 1 / 0"))

        with patch.object(self.assignment, "_persist_first_assignment", side_effect=fail_after_business_flush):
            with self.assertRaises(DBAPIError):
                await self.assignment.start_assignment(request_id)
        persistence = await self.committed(request_id, contractors)
        self.assert_claim_only(persistence)
        self.assertEqual(persistence["operation"]["last_failure_code"], DispatchFailureCode.FINALIZE_PERSISTENCE)

        commit_id, contractors = await self.card(0)
        async with self.commit_failure(commit_id, "assignment_no_candidates"):
            response = await self.client.post(f"{fx.REQUESTS}/{commit_id}/assign")
        self.assertEqual((response.status_code, response.text), (500, "Internal Server Error"))
        commit = await self.committed(commit_id, contractors)
        self.assert_claim_only(commit)
        self.assertEqual(commit["operation"]["last_failure_code"], DispatchFailureCode.FINALIZE_COMMIT)
        self.observe("FR-08", persistence=persistence, commit=commit)

    async def test_latest_failure_and_stale_owner_after_takeover(self):
        request_id, contractors = await self.card()
        marker = "SYNTH_STAB07C_DIFFERENT_FAILURE_STAGE"
        original_prepare = self.assignment._prepare_assignment
        snapshots = []

        async def prepare(snapshot):
            snapshots.append(snapshot)
            return await original_prepare(snapshot)

        with patch.object(self.notifications, "send_offer",
                          side_effect=NotificationServiceError(NotificationStage.SEND_OFFER)), patch.object(
            self.assignment, "_prepare_assignment", side_effect=prepare
        ):
            with self.assertRaises(NotificationServiceError):
                await self.assignment.start_assignment(request_id)
        before = await self.committed(request_id, contractors)
        old_owner = before["operation"]["owner_token"]
        self.assertEqual(before["operation"]["last_failure_code"], DispatchFailureCode.SEND_OFFER)
        await self.expire_lease(request_id)
        with patch.object(self.assignment._ranking_client, "rank_candidates", side_effect=ValueError(marker)), patch.object(
            sla, "register_escalation", side_effect=RuntimeError(marker)
        ):
            with self.assertRaises(NotificationServiceError):
                await self.assignment.recover_dispatch(request_id, snapshots[0].revision)
        takeover = await self.committed(request_id, contractors)
        self.assert_claim_only(takeover)
        self.assertNotEqual(takeover["operation"]["owner_token"], old_owner)
        self.assertEqual(takeover["operation"]["attempt_count"], 2)
        self.assertEqual(takeover["operation"]["last_failure_code"], DispatchFailureCode.NOTIFY_ESCALATION)
        await self.assignment._record_finalize_failure(snapshots[0], old_owner, DispatchFailureCode.FINALIZE_COMMIT)
        after = await self.committed(request_id, contractors)
        self.assertEqual(after, takeover)
        self.assertNotIn(marker, str(after))
        self.observe("FR-OWNERSHIP", before=before, takeover=takeover, after_stale_owner=after)

    async def test_current_owner_cannot_record_for_superseded_revision(self):
        request_id, contractors = await self.card()
        token = uuid.uuid4()
        snapshot = await self.assignment._dispatch_service.claim_dispatch(request_id, owner_token=token)
        await self.adjust_attempt(request_id, revision=snapshot.revision + 1, validated_revision=snapshot.revision + 1)
        before = await self.committed(request_id, contractors)
        await self.assignment._record_finalize_failure(snapshot, token, DispatchFailureCode.SEND_OFFER)
        after = await self.committed(request_id, contractors)
        self.assertEqual(after, before)
        self.assertIsNone(after["operation"]["last_failure_code"])
        self.observe("FR-OWNERSHIP", branch="revision_changed", before=before, after=after)

    async def test_diagnostic_write_rollback_preserves_original_exception(self):
        request_id, contractors = await self.card()
        original_error = NotificationServiceError(NotificationStage.SEND_OFFER)
        marker = "SYNTH_STAB07C_DIAGNOSTIC_COMMIT_ROLLBACK"
        original_exit = AsyncSessionTransaction.__aexit__
        intercepted = []

        async def exit_transaction(transaction, exc_type, exc, tb):
            if exc is None and any(isinstance(row, DispatchOperation) and row.last_failure_code
                                   for row in transaction.session.dirty):
                failure = RuntimeError(marker)
                await original_exit(transaction, type(failure), failure, failure.__traceback__)
                intercepted.append(True)
                raise failure
            return await original_exit(transaction, exc_type, exc, tb)

        with self.assertLogs("services.assignment_service", "WARNING") as logs, patch.object(
            self.notifications, "send_offer", side_effect=original_error
        ), patch.object(AsyncSessionTransaction, "__aexit__", new=exit_transaction):
            with self.assertRaises(NotificationServiceError) as raised:
                await self.assignment.start_assignment(request_id)
        self.assertIs(raised.exception, original_error)
        self.assertEqual(intercepted, [True])
        self.assertNotIn(marker, str(logs.output))
        self.assertIn("code=module5_send_offer_failed", str(logs.output))
        self.assertFalse(any(record.exc_info for record in logs.records))
        after = await self.committed(request_id, contractors)
        self.assert_claim_only(after)
        self.assertIsNone(after["operation"]["last_failure_code"])
        self.observe("FR-OWNERSHIP", branch="diagnostic_rollback", committed=after, logs=logs.output)
