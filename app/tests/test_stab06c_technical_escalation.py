"""Escalation identifier lifecycle and operator visibility on real PostgreSQL."""
from datetime import timedelta
import uuid
from unittest.mock import patch

import stab06c_fixtures as fx
from models.dispatch_operation import DispatchFailureCode
from models.sla_case import SlaCase
from schemas.selection_contracts import EscalationEvent, EscalationReason
from services import sla
from services.module5_client import REASON_MAP
from services.selection_contracts import NotificationServiceError, NotificationStage


class Escalations(fx.DiagnosticFixture):
    async def direct_escalation(self, reason, *, with_assignment=True, rollback=False):
        if with_assignment:
            request_id, _, assigned = await self.open_offer()
            assignment_id = uuid.UUID(assigned["id"])
        else:
            request_id, _ = await self.card(0)
            assignment_id = None
        observed = {}
        original_init = SlaCase.__init__

        def init(case, *args, **kwargs):
            original_init(case, *args, **kwargs)
            observed["after_constructor"] = case.id

        async with self.sessions() as db:
            original_add = db.add

            def add(case, *args, **kwargs):
                original_add(case, *args, **kwargs)
                observed["after_add"] = case.id

            event = EscalationEvent(assignment_id=assignment_id, request_id=request_id, request_revision=1,
                                    reason=reason, attempts_made=int(with_assignment), escalated_at=await self.db_time())
            with patch.object(SlaCase, "__init__", new=init), patch.object(db, "add", side_effect=add):
                result = await self.notifications.notify_escalation(db, event)
            case = next(row for row in db.new if isinstance(row, SlaCase))
            observed["at_dto_before_flush"] = case.id
            observed["dto"] = result.model_dump(mode="json")
            await db.flush()
            observed["after_flush"] = case.id
            observed["before_commit_external_sla_count"] = len((await self.committed(request_id))["sla"])
            if rollback:
                await db.rollback()
            else:
                await db.commit()
        if not rollback:
            async with self.sessions.begin() as db:
                repeated = await self.notifications.notify_escalation(db, event)
            self.assertEqual(repeated, result)
        state = await self.committed(request_id)
        self.observe("ES-03" if rollback else "ES-01", reason=reason, request_id=request_id,
                     assignment_id=assignment_id, observed=observed, sla=state["sla"], rollback=rollback)
        self.assertTrue(result.accepted)
        generated = uuid.UUID(result.escalation_id)
        self.assertEqual(generated.version, 4)
        for boundary in ("after_constructor", "after_add", "at_dto_before_flush", "after_flush"):
            self.assertEqual(observed[boundary], generated, boundary)
        self.assertEqual(observed["before_commit_external_sla_count"], 0)
        if rollback:
            self.assertEqual(state["sla"], [])
        else:
            self.assertEqual(len(state["sla"]), 1)
            self.assertEqual(state["sla"][0]["id"], observed["after_flush"])
            self.assertEqual(state["sla"][0]["violation_reason"], REASON_MAP[reason])
        return observed, state

    async def test_es01_dto_has_committed_uuid(self):
        observed, state = await self.direct_escalation(EscalationReason.NO_CANDIDATES, with_assignment=False)
        self.assertEqual(observed["dto"]["escalation_id"], str(state["sla"][0]["id"]))

    async def test_es03_generated_id_does_not_survive_rollback(self):
        await self.direct_escalation(EscalationReason.NO_CANDIDATES, rollback=True)

    async def test_es02_reasons_and_production_consumers(self):
        original = self.notifications.notify_escalation
        responses = {}

        async def record(db, event):
            result = await original(db, event)
            responses[event.request_id] = dict(event=event.model_dump(mode="json"), dto=result.model_dump(mode="json"))
            return result

        for reason in EscalationReason:
            with self.subTest(reason=reason), patch.object(self.notifications, "notify_escalation", side_effect=record):
                if reason in (EscalationReason.WINDOW_TIMEOUT, EscalationReason.ALL_CANDIDATES_EXHAUSTED):
                    request_id, _, assignment = await self.open_offer()
                    if reason == EscalationReason.WINDOW_TIMEOUT:
                        row = (await self.committed(request_id))["assignments"][0]
                        now = row["window_expires_at"] + timedelta(milliseconds=1)
                        with self.scope_timeouts(request_id), patch(
                            "services.assignment_service._utc_now", return_value=now
                        ):
                            response = await self.client.post(fx.TIMEOUTS)
                    else:
                        response = await self.client.post(self.transition_url(assignment, "reject"))
                else:
                    request_id, _ = await self.card(int(reason == EscalationReason.RANKING_UNAVAILABLE))
                    if reason == EscalationReason.RANKING_UNAVAILABLE:
                        with patch.object(self.assignment._ranking_client, "rank_candidates",
                                          side_effect=ValueError("synthetic_ranking_boundary")):
                            response = await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
                    else:
                        response = await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
                state = await self.committed(request_id)
                result = responses.get(request_id)
                get = await self.client.get(f"{fx.REQUESTS}/{request_id}/assignment")
                queue = await self.client.get(fx.ESCALATIONS)
                operator_cases = [row for row in queue.json()["cases"] if row["request_id"] == str(request_id)]
                self.observe("ES-02", reason=reason, notification=result, committed=state,
                             http=[response.status_code, get.status_code, queue.status_code],
                             transition_response_fields=sorted(response.json()), get_response_fields=sorted(get.json()),
                             operator_cases=operator_cases)
                self.assertEqual((response.status_code, get.status_code, queue.status_code), (200, 200, 200))
                self.assertEqual(result["event"]["reason"], reason)
                self.assertEqual(result["event"]["assignment_id"], get.json()["id"])
                self.assertTrue(result["dto"]["accepted"])
                self.assertEqual(len(state["sla"]), 1)
                self.assertEqual(state["sla"][0]["violation_reason"], REASON_MAP[reason])
                self.assertEqual(state["sla"][0]["details"]["source_reason"], reason)
                self.assertNotIn("escalation_id", response.json())
                self.assertNotIn("escalation_id", get.json())
                self.assertEqual(len(operator_cases), 1)
                row, persisted = operator_cases[0], state["sla"][0]
                self.assertEqual(uuid.UUID(result["dto"]["escalation_id"]), persisted["id"])
                self.assertEqual(row["id"], str(persisted["id"]))
                self.assertEqual(row["request_id"], result["event"]["request_id"])
                self.assertEqual(row["details"]["assignment_id"], result["event"]["assignment_id"])
                self.assertEqual(row["details"]["request_revision"], result["event"]["request_revision"])
                self.assertEqual((row["stage"], row["state"], row["violation_reason"]),
                                 ("assignment", "escalated", REASON_MAP[reason]))

    async def persistent_failure(self):
        request_id, contractors = await self.card()
        original_offer = self.notifications.send_offer
        timeline, calls = [], []

        async def fail(db, event):
            claim = await self.committed(request_id, contractors)
            calls.append(dict(operation=claim["operation"], event_id=event.attempt_id))
            raise NotificationServiceError(NotificationStage.SEND_OFFER)

        with fx.logs() as sink, patch.object(self.notifications, "send_offer", side_effect=fail):
            initial = await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
            for _ in range(self.config.DISPATCH_MAX_ATTEMPTS + 1):
                state = await self.committed(request_id, contractors)
                timeline.append(state)
                if state["operation"]["status"] != "running":
                    break
                await self.expire_lease(request_id)
                await self.run_recovery(request_id)
        self.observe("FR-03", initial_http=[initial.status_code, initial.text], attempts=calls, timeline=timeline,
                     recovery_logs=[row["message"] for row in sink.records if row["logger"] == "services.dispatch_recovery"],
                     configured_max=self.config.DISPATCH_MAX_ATTEMPTS)
        terminal = timeline[-1]
        self.assertEqual(initial.status_code, 500)
        self.assertEqual(len(calls), self.config.DISPATCH_MAX_ATTEMPTS)
        self.assertEqual(len({row["operation"]["owner_token"] for row in calls}), len(calls))
        for state in timeline[:-1]:
            self.assert_claim_only(state)
            self.assertEqual(state["operation"]["last_failure_code"], DispatchFailureCode.SEND_OFFER)
        self.assertEqual(terminal["operation"]["status"], "failed")
        self.assertEqual(terminal["operation"]["last_failure_code"], DispatchFailureCode.SEND_OFFER)
        self.assertEqual(terminal["operation"]["last_error_code"], "attempts_exhausted")
        self.assertEqual(terminal["request"]["status"], "escalated")
        self.assertEqual(terminal["history"][-1]["reason_code"], "dispatch_attempts_exhausted")
        for table in ("sla", "assignments", "attempts", "recommendations"):
            self.assertEqual(terminal[table], [])
        return request_id, contractors, terminal, original_offer

    async def test_es04_terminal_failure_and_es06_resolution(self):
        request_id, contractors, terminal, original_offer = await self.persistent_failure()
        request_url = f"{fx.REQUESTS}/{request_id}"
        queue = await self.client.get(fx.ESCALATIONS)
        by_state = await self.client.get(fx.ESCALATIONS, params={"state": "escalated"})
        list_requests = await self.client.get(fx.REQUESTS, params={"status": "escalated"})
        detail = await self.client.get(request_url)
        result = await self.client.get(request_url + "/assignment")
        stats = await self.client.get(f"{fx.REQUESTS}/stats/summary")
        openapi = await self.client.get("/openapi.json")
        self.assertEqual(openapi.status_code, 200)
        routes = sorted(path for path in openapi.json()["paths"] if path.startswith("/api/v1"))
        queue_rows = [item for item in queue.json()["cases"] if item["request_id"] == str(request_id)]
        filtered_rows = [item for item in by_state.json()["cases"] if item["request_id"] == str(request_id)]
        found = [item for item in list_requests.json()["items"] if item["id"] == str(request_id)]
        self.observe("ES-05", queue=[queue.status_code, queue_rows], queue_filtered=[by_state.status_code, filtered_rows],
                     list=[list_requests.status_code, [{k: row[k] for k in ("id", "status", "revision")} for row in found]],
                     detail=[detail.status_code, sorted(detail.json())], assignment=[result.status_code, result.json()],
                     stats=[stats.status_code, stats.json()], registered_api=routes)
        self.assertEqual([queue.status_code, by_state.status_code, list_requests.status_code,
                          detail.status_code, result.status_code], [200, 200, 200, 200, 404])
        self.assertEqual(found[0]["status"], "escalated")
        self.assertEqual(queue_rows, [])
        self.assertEqual(filtered_rows, [])
        self.assertNotIn("attempts_exhausted", detail.text)
        self.assertNotIn("operation_id", detail.json())

        with patch.object(self.notifications, "send_offer", wraps=original_offer) as restored:
            retry = await self.client.post(request_url + "/assign")
            await self.run_recovery(request_id)
            await self.assignment.recover_dispatch(request_id, terminal["request"]["revision"])
            self.assertEqual(restored.await_count, 0)
        resolve = await self.client.post(f"{fx.ESCALATIONS}/{terminal['operation']['id']}/resolve")
        revise = await self.client.patch(request_url, json={"expected_revision": terminal["request"]["revision"],
                                                           "operator_notes": "Synthetic operator note"})
        cancel = await self.client.delete(request_url)
        parse = await self.client.post(request_url + "/parse")
        finish = await self.client.post(request_url + "/complete")
        after = await self.committed(request_id, contractors)
        actions = {name: [resp.status_code, resp.json()] for name, resp in (
            ("assign", retry), ("resolve_with_operation_uuid", resolve), ("patch", revise),
            ("cancel", cancel), ("parse", parse), ("complete", finish),
        )}
        self.observe("ES-06", resolution=actions, committed=after, terminal=terminal)
        self.assertEqual(retry.status_code, 409)
        self.assertEqual(resolve.status_code, 404)
        self.assertEqual(revise.status_code, 409)
        self.assertEqual(cancel.status_code, 409)
        self.assertEqual(parse.status_code, 409)
        self.assertEqual(finish.status_code, 409)
        self.assertEqual(after, terminal)

    async def test_es05_terminal_failure_exposes_actionable_operator_reason(self):
        request_id, _, terminal, _ = await self.persistent_failure()
        detail = await self.client.get(f"{fx.REQUESTS}/{request_id}")
        queue = await self.client.get(fx.ESCALATIONS)
        listing = await self.client.get(fx.REQUESTS, params={"status": "escalated"})
        self.assertEqual((detail.status_code, listing.status_code, queue.status_code), (200, 200, 200))
        row = next(item for item in listing.json()["items"] if item["id"] == str(request_id))
        self.assertEqual((row["status"], row["revision"]), ("escalated", terminal["request"]["revision"]))
        self.assertNotIn("dispatch_failure", row)
        self.assertFalse(any(item["request_id"] == str(request_id) for item in queue.json()["cases"]))
        expected = dict(operation_id=str(terminal["operation"]["id"]), request_id=str(request_id),
                        request_revision=terminal["request"]["revision"], status="failed",
                        failure_code="module5_send_offer_failed", terminal_code="attempts_exhausted")
        projection = detail.json().get("dispatch_failure")
        self.observe("ES-05", projection=projection, expected=expected, list_fields=sorted(row),
                     queue_has_technical_case=False)
        self.assertEqual(projection, expected, "request detail lacks the structured technical diagnosis")


    async def test_fr03_budget_terminal_records_distinct_code(self):
        request_id, contractors = await self.card()
        with patch.object(self.notifications, "send_offer",
                          side_effect=NotificationServiceError(NotificationStage.SEND_OFFER)) as offer:
            initial = await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
            failed = await self.committed(request_id, contractors)
            await self.expire_lease(request_id, budget=True)
            await self.run_recovery(request_id)
        terminal = await self.committed(request_id, contractors)
        self.observe("FR-03", branch="budget_exhausted", initial_http=initial.status_code,
                     timeline=[failed, terminal], action_count=offer.await_count)
        self.assertEqual(initial.status_code, 500)
        self.assert_claim_only(failed)
        self.assertEqual(offer.await_count, 1)
        self.assertEqual(terminal["operation"]["last_error_code"], "budget_exhausted")
        self.assertEqual(terminal["operation"]["status"], "failed")
        self.assertEqual(terminal["operation"]["last_failure_code"], DispatchFailureCode.SEND_OFFER)
        self.assertEqual(terminal["request"]["status"], "escalated")
        self.assertEqual(terminal["sla"], [])
