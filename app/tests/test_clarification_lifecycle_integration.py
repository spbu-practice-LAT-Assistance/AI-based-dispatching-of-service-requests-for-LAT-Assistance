"""STAB-06A. Public HTTP, committed SQL read-back and controlled watcher time."""
import json
import logging
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import test_request_parse as parse_fixtures
import test_request_processing as fixtures
from _isolated_settings import isolated_settings

with isolated_settings():
    import database
    from config import Settings
    from main import app
    from models.assignment import Assignment, AssignmentAttempt, Recommendation
    from models.contractor import Contractor
    from models.dispatch_operation import DispatchOperation
    from models.request import ServiceRequest
    from models.sla_case import SlaCase
    from nlp_config import NLPSettings
    from routers.assignments import get_assignment_service
    from services import clarification, dispatch_operations
    from services.assignment_service import AssignmentService
    from services.module5_client import Module5ClientImpl

API = "/api/v1/requests"
WAIT = 30
READY = parse_fixtures.ready_fields(location_lat=55.1, location_lon=37.2,
                                   destination_lat=55.12, destination_lon=37.23)
INCOMPLETE = {**READY, "vehicle_category": None}


class ClarificationFixture(fixtures.RequestProcessingPostgresFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        engine = create_async_engine(self.url, hide_parameters=True, poolclass=NullPool)
        self.addAsyncCleanup(engine.dispose)
        self.readers = async_sessionmaker(engine)
        self.enterContext(patch.object(database, "async_session", self.sessions))
        self.enterContext(patch("routers.requests.settings", NLPSettings(_env_file=None, NLP_PROVIDER="mock")))
        self.dispatch = AssignmentService(
            self.sessions, module5_client=Module5ClientImpl(),
            app_settings=Settings(_env_file=None, SELECTION_RANKING_PROVIDER="module3",
                                  ROUTING_PROVIDER="mock", SELECTION_NOTIFICATION_PROVIDER="module5",
                                  SELECTION_ATTEMPT_TIMEOUT_SECONDS=60, SELECTION_WINDOW_TIMEOUT_SECONDS=240),
        )
        self.enterContext(patch.dict(app.dependency_overrides, {get_assignment_service: lambda: self.dispatch}))
        self.client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://synthetic",
        ))
        self.request_ids = set()
        self.contractor_ids = set()
        self.actions = []
        handler = logging.Handler()
        handler.emit = lambda record: self.actions.append({"level": record.levelname, "message": record.getMessage()})
        self.enterContext(patch.object(clarification.logger, "level", logging.INFO))
        clarification.logger.addHandler(handler)
        self.addCleanup(clarification.logger.removeHandler, handler)
        await self.assert_clean()
        self.addAsyncCleanup(self.cleanup_rows)

    def publish(self, event_type, label, value):
        print("STAB06A_OBSERVATION " + json.dumps(
            {"test_id": self.id(), "type": event_type, "label": label, "value": value},
            ensure_ascii=False, default=str,
        ), flush=True)

    async def assert_clean(self):
        async with self.readers() as db:
            counts = {model.__tablename__: await db.scalar(select(func.count()).select_from(model))
                      for model in (ServiceRequest, SlaCase, DispatchOperation, Assignment, Contractor)}
        self.publish("sql", "isolation", counts)
        self.assertFalse(any(counts.values()), counts)

    async def cleanup_rows(self):
        async with self.sessions.begin() as db:
            for model in (Assignment, Recommendation, fixtures.RequestStatusHistory, SlaCase, DispatchOperation):
                await db.execute(delete(model).where(model.request_id.in_(self.request_ids)))
            await db.execute(delete(ServiceRequest).where(ServiceRequest.id.in_(self.request_ids)))
            await db.execute(delete(Contractor).where(Contractor.id.in_(self.contractor_ids)))
        self.request_ids.clear()
        self.contractor_ids.clear()
        await self.assert_clean()

    async def http(self, method, path, *, payload=None, expected=None, label=None):
        response = await self.client.request(method, path, json=payload)
        body = response.json() if response.headers.get("content-type", "").startswith("application/json") else response.text
        self.publish("http", label or path, {"method": method, "path": path, "status": response.status_code, "body": body})
        if expected is not None:
            self.assertEqual(response.status_code, expected, body)
        return response.status_code, body

    async def intake(self, payload=INCOMPLETE, *, status="needs_clarification"):
        _, body = await self.http("POST", API, payload=payload, expected=201, label="create")
        request_id = UUID(body["id"])
        self.request_ids.add(request_id)
        parsed = await self.parse(request_id, status)
        self.assertEqual(parsed["revision"], 1)
        self.assertEqual(parsed["validated_revision"], 1)
        return request_id, parsed

    async def parse(self, request_id, status):
        _, body = await self.http("POST", f"{API}/{request_id}/parse", expected=200, label="parse")
        self.assertEqual(body["status"], status, body)
        _, got = await self.http("GET", f"{API}/{request_id}", expected=200, label="get after parse")
        for field in ("status", "revision", "validated_revision", "missing_fields", "blocking_reasons", "parsed_data"):
            self.assertEqual(body.get(field), got.get(field))
        return body

    async def repair(self, request_id, *, revision=1, **overrides):
        _, edited = await self.http("PATCH", f"{API}/{request_id}", expected=200, label="significant patch",
                                    payload={"expected_revision": revision, "vehicle_category": "passenger_car",
                                             **overrides})
        self.assertEqual(edited["revision"], revision + 1)
        self.assertIsNone(edited["validated_revision"])
        _, detail = await self.assign(request_id, expected=409, label="assign before parse")
        self.assertEqual(detail["detail"], "request_not_ready")
        unvalidated = await self.state(request_id, "after PATCH and rejected claim")
        for name in ("dispatch_operations", "recommendations", "assignments", "assignment_attempts"):
            self.assertEqual(unvalidated[name], [])
        parsed = await self.parse(request_id, "parsed")
        self.assertEqual((parsed["revision"], parsed["validated_revision"]), (revision + 1, revision + 1))
        await self.state(request_id, "ready revision")
        return parsed

    async def add_contractor(self):
        contractor_id = str(uuid4())
        self.contractor_ids.add(contractor_id)
        async with self.sessions.begin() as db:
            db.add(Contractor(
                id=contractor_id, name="Учебный эвакуатор", is_active=True, is_available=True,
                latitude=55.1005, longitude=37.2005, service_types=["towing"], service_area=["Москва"],
                vehicle_types=["эвакуатор"], avg_response_minutes=10, active_requests_count=0,
                max_concurrent_requests=2, empty_profile=dict(height_m=2.6, width_m=2.2, length_m=6, weight_t=3),
                loaded_profile=dict(height_m=3.2, width_m=2.2, length_m=6, weight_t=4.5),
            ))
        return contractor_id

    async def assign(self, request_id, *, expected=None, label="assign"):
        return await self.http("POST", f"{API}/{request_id}/assign", expected=expected, label=label)

    async def accept(self, state):
        assignment, = state["assignments"]
        attempt, = state["assignment_attempts"]
        self.assertGreater(attempt["eta_to_pickup_seconds"], 0)
        return await self.http("POST", f"/api/v1/assignments/{assignment['id']}/attempts/{attempt['id']}/accept",
                               expected=200, label="accept offer")

    async def state(self, request_id, label):
        async with self.readers() as db:
            result = {"reader_pid": await db.scalar(select(func.pg_backend_pid())),
                      "database_now": await db.scalar(select(func.clock_timestamp()))}
            for model, predicate in (
                (ServiceRequest, ServiceRequest.id == request_id),
                (fixtures.RequestStatusHistory, fixtures.RequestStatusHistory.request_id == request_id),
                (SlaCase, SlaCase.request_id == request_id),
                (DispatchOperation, DispatchOperation.request_id == request_id),
                (Assignment, Assignment.request_id == request_id),
                (Recommendation, Recommendation.request_id == request_id),
                (AssignmentAttempt, AssignmentAttempt.assignment_id.in_(
                    select(Assignment.id).where(Assignment.request_id == request_id))),
                (Contractor, Contractor.id.in_(self.contractor_ids)),
            ):
                rows = (await db.execute(select(model.__table__).where(predicate))).mappings()
                result[model.__tablename__] = [dict(row) for row in rows]
            result["has_dispatch_records"] = await dispatch_operations.has_dispatch_records(db, request_id)
            result["existing_result"] = await dispatch_operations.existing_result(
                db, request_id, result["service_requests"][0]["revision"],
            )
        self.publish("sql", label, result)
        return result

    def assert_durable_result(self, state):
        operation, = state["dispatch_operations"]
        assignment, = state["assignments"]
        self.assertEqual(operation["request_revision"], 2)
        self.assertEqual(assignment["request_revision"], 2)
        self.assertEqual(operation["status"], "completed")
        self.assertEqual(len(state["assignment_attempts"]), 1)

    def assert_execution(self, state):
        execution, = [row for row in state["sla_cases"] if row["stage"] == "execution"]
        self.assertEqual(execution["state"], "open")
        self.assertEqual(state["assignments"][0]["status"], "assigned")
        self.assertEqual(state["contractors"][0]["active_requests_count"], 1)
        assignment, = state["assignments"]
        request, = state["service_requests"]
        self.assertEqual(execution["details"]["assignment_id"], str(assignment["id"]))
        self.assertGreater(request["estimated_arrival_minutes"], 0)
        self.assertEqual(execution["deadline"], assignment["completed_at"]
                         + timedelta(minutes=request["estimated_arrival_minutes"]))

    async def watcher(self, operation, now, max_notices=2):
        before = len(self.actions)
        async with self.sessions.begin() as db:
            pid = await db.scalar(select(func.pg_backend_pid()))
            if operation == "pending":
                rows = {"started": await clarification.process_pending(db, now, WAIT)}
            else:
                rows = await clarification.process_overdue(db, now=now, wait_seconds=WAIT, max_notices=max_notices)
            await db.flush()
            ids = {key: [case.id for case in cases] for key, cases in rows.items()}
        self.publish("watcher", operation, {"now": now, "pid": pid, "ids": ids, "actions": self.actions[before:]})
        return ids

    async def open_case(self, request_id):
        now = await self.db_time()
        opened = await self.watcher("pending", now)
        state = await self.state(request_id, "initial clarification")
        row, = state["sla_cases"]
        self.assertEqual(opened["started"], [row["id"]])
        self.assertEqual((row["stage"], row["state"], row["violation_reason"]),
                         ("assignment", "open", "needs_clarification"))
        self.assertEqual(row["details"]["request_revision"], 1)
        self.assertEqual(row["details"]["notice_count"], 1)
        self.assertEqual(row["deadline"], now + timedelta(seconds=WAIT))
        return now, row

    async def resolve(self, case_id):
        await self.http("POST", f"/api/v1/escalations/{case_id}/resolve", expected=200, label="operator resolve")

    async def assign_and_read(self, request_id):
        status, body = await self.assign(request_id)
        await self.http("GET", f"{API}/{request_id}/assignment", label="get assignment result")
        return status, body, await self.state(request_id, "after assign")


@skipUnless(fixtures.DATABASE_URL, "isolated PostgreSQL required")
class ClarificationLifecycle(ClarificationFixture):
    async def test_cl01_old_open(self):
        await self.add_contractor()
        request_id, _ = await self.intake()
        _, row = await self.open_case(request_id)
        await self.repair(request_id)
        status, body, state = await self.assign_and_read(request_id)
        self.assertEqual(status, 200, (body, state["has_dispatch_records"], state["existing_result"]))
        historical, = state["sla_cases"]
        self.assertEqual(historical["id"], row["id"])
        self.assertEqual(historical["state"], "closed")
        self.assertIsNotNone(historical["closed_at"])
        self.assertEqual(historical["details"], {**row["details"], "closure_reason": "revision_superseded"})
        for key in ("deadline", "violation_reason", "created_at", "escalated_at"):
            self.assertEqual(historical[key], row[key])
        self.assert_durable_result(state)
        _, duplicate = await self.assign(request_id, expected=409, label="duplicate claim")
        self.assertEqual(duplicate["detail"], "dispatch_already_started")
        await self.accept(state)
        accepted = await self.state(request_id, "accepted with closed clarification history")
        self.assert_execution(accepted)
        self.assertIn(historical, accepted["sla_cases"])

    async def test_cl02_no_clarification_control(self):
        await self.add_contractor()
        request_id, _ = await self.intake()
        await self.repair(request_id)
        status, body, state = await self.assign_and_read(request_id)
        self.assertEqual(status, 200, body)
        self.assertEqual(len(state["assignment_attempts"]), 1)
        self.assertEqual(state["assignments"][0]["request_revision"], 2)
        await self.assign(request_id, expected=409, label="duplicate claim")
        await self.accept(state)
        accepted = await self.state(request_id, "accepted without historical clarification")
        self.assertEqual(accepted["contractors"][0]["active_requests_count"], 1)
        execution, = accepted["sla_cases"]
        self.assertEqual((execution["stage"], execution["state"]), ("execution", "open"))

    async def test_cl03_closed(self):
        await self.add_contractor()
        request_id, _ = await self.intake()
        now, row = await self.open_case(request_id)
        await self.resolve(row["id"])
        await self.http("POST", f"/api/v1/escalations/{row['id']}/resolve", expected=409, label="duplicate resolve")
        closed, = (await self.state(request_id, "operator closed"))["sla_cases"]
        self.assertEqual(closed["state"], "closed")
        self.assertIsNotNone(closed["closed_at"])
        self.assertEqual(closed["details"], row["details"])
        self.assertEqual(closed["violation_reason"], row["violation_reason"])
        await self.repair(request_id)
        status, body, state = await self.assign_and_read(request_id)
        self.assertEqual(state["sla_cases"][0]["closed_at"], closed["closed_at"])
        self.assertEqual(status, 200, body)

    async def test_cl04_escalated(self):
        await self.add_contractor()
        request_id, _ = await self.intake()
        now, row = await self.open_case(request_id)
        await self.watcher("overdue", row["deadline"])
        next_deadline = row["deadline"] + timedelta(seconds=WAIT)
        await self.watcher("overdue", next_deadline)
        escalation, = (await self.state(request_id, "escalated"))["sla_cases"]
        self.assertEqual(escalation["state"], "escalated")
        self.assertEqual(escalation["details"]["notice_count"], 2)
        await self.repair(request_id)
        _, blocked = await self.assign(request_id, expected=409, label="awaits operator decision")
        self.assertEqual(blocked["detail"], "clarification_escalation_unresolved")
        await self.watcher("pending", next_deadline)
        await self.watcher("overdue", next_deadline)
        after = await self.state(request_id, "ready revision after overdue and pending passes")
        self.assertEqual(after["sla_cases"], [escalation])
        self.assertEqual(after["dispatch_operations"], [])
        await self.resolve(row["id"])
        status, body, state = await self.assign_and_read(request_id)
        self.assertEqual(status, 200, body)
        self.assert_durable_result(state)

    async def test_cl05_repeat_pending_same_revision(self):
        request_id, _ = await self.intake()
        now, row = await self.open_case(request_id)
        for offset in (1, 2, 3):
            result = await self.watcher("pending", now + timedelta(seconds=offset))
            self.assertEqual(result["started"], [])
        state = await self.state(request_id, "three repeat passes")
        self.assertEqual(state["sla_cases"], [row])
        self.assertEqual(len(self.actions), 1)

    async def test_cl06_reopen_after_escalated_or_closed(self):
        for terminal in ("escalated", "closed"):
            with self.subTest(terminal=terminal):
                request_id, _ = await self.intake()
                now, row = await self.open_case(request_id)
                if terminal == "closed":
                    await self.resolve(row["id"])
                else:
                    await self.watcher("overdue", row["deadline"], max_notices=1)
                before = len(self.actions)
                result = await self.watcher("pending", row["deadline"])
                self.assertEqual(result["started"], [])
                expected, = (await self.state(request_id, f"same revision after {terminal}"))["sla_cases"]
                self.assertEqual(expected["state"], terminal)
                self.assertEqual(expected["id"], row["id"])
                await self.watcher("overdue", row["deadline"] + timedelta(seconds=WAIT), max_notices=1)
                after = await self.state(request_id, f"repeat deadline after {terminal}")
                self.assertEqual(after["sla_cases"], [expected])
                self.assertEqual(len(self.actions), before)
                await self.cleanup_rows()

        request_id, _ = await self.intake()
        now, row = await self.open_case(request_id)
        await self.resolve(row["id"])
        await self.http("PATCH", f"{API}/{request_id}", expected=200, label="edit after operator close",
                        payload={"expected_revision": 1, "location_address": "Учебный проезд, 8"})
        parsed = await self.parse(request_id, "needs_clarification")
        result = await self.watcher("pending", now)
        new_case, = result["started"]
        state = await self.state(request_id, "new incomplete after operator closes previous revision")
        self.assertTrue(any(case["id"] == new_case and case["details"]["request_revision"] == parsed["revision"]
                            for case in state["sla_cases"]))

    async def test_cl07_old_open_suppresses_new_incomplete_revision(self):
        request_id, _ = await self.intake()
        now, initial = await self.open_case(request_id)
        await self.http("PATCH", f"{API}/{request_id}", expected=200, label="edit incomplete revision",
                        payload={"expected_revision": 1, "location_address": "Учебный проезд, 8"})
        parsed = await self.parse(request_id, "needs_clarification")
        result = await self.watcher("pending", now)
        self.assertEqual(len(result["started"]), 1, "historical OPEN case suppressed the new incomplete revision")
        after = await self.state(request_id, "new incomplete with history")
        old, current = sorted(after["sla_cases"], key=lambda row: row["details"]["request_revision"])
        self.assertEqual(old["id"], initial["id"])
        self.assertEqual(old["state"], "closed")
        self.assertIsNotNone(old["closed_at"])
        self.assertEqual(old["details"], {**initial["details"], "closure_reason": "revision_superseded"})
        self.assertEqual(old["violation_reason"], initial["violation_reason"])
        self.assertEqual(old["deadline"], initial["deadline"])
        self.assertEqual(current["id"], result["started"][0])
        self.assertEqual(current["state"], "open")
        self.assertEqual(current["details"]["request_revision"], parsed["revision"])
        self.assertEqual(len(self.actions), 2)

    async def reason_workflow(self, payload, expected_missing, *, escalate=False):
        request_id, parsed = await self.intake(payload)
        reasons = parsed["blocking_reasons"]
        self.assertEqual(bool(parsed["missing_fields"]), expected_missing)
        self.assertIn({"code": "blocking_conflict", "paths": ["city"]}, reasons)
        await self.state(request_id, "blocking reason before watcher")
        before = len(self.actions)
        _, row = await self.open_case(request_id)
        self.assertEqual(row["details"]["missing_fields"], parsed["missing_fields"])
        await self.watcher("overdue", row["deadline"])
        reminded, = (await self.state(request_id, "blocking reason after reminder"))["sla_cases"]
        snapshots = [row, reminded]
        if escalate:
            await self.watcher("overdue", reminded["deadline"])
            escalated, = (await self.state(request_id, "blocking reason after escalation"))["sla_cases"]
            self.assertEqual(escalated["state"], "escalated")
            snapshots.append(escalated)
        await self.repair(request_id, raw_text=None, service_type=READY["service_type"])
        historical, = (await self.state(request_id, "blocking reason after repair"))["sla_cases"]
        self.assertEqual(historical["state"], "escalated" if escalate else "closed")
        snapshots.append(historical)
        self.assertEqual(len(self.actions[before:]), 3 if escalate else 2)
        for action in self.actions[before:]:
            self.assertIn(f"blocking_reasons={reasons}", action["message"])
            self.assertNotIn("Казань", action["message"])
            self.assertNotIn("Москва", action["message"])
            self.assertNotIn("После ДТП", action["message"])
        allowed = {"missing_fields", "blocking_reasons", "request_revision", "notice_count",
                   "last_notice_at", "initial_deadline", "closure_reason"}
        for observed in snapshots:
            details = observed["details"]
            self.assertLessEqual(set(details), allowed)
            self.assertEqual(details["blocking_reasons"], reasons)
            self.assertEqual(details["missing_fields"], parsed["missing_fields"])
            self.assertEqual(details["request_revision"], 1)
            self.assertEqual(details["initial_deadline"], row["deadline"].isoformat())

    async def test_cl12_blocker_without_missing_fields(self):
        await self.reason_workflow({**READY, "raw_text": "Казань. После ДТП нужен эвакуатор."}, False)

    async def test_cl13_missing_fields_control(self):
        request_id, parsed = await self.intake()
        self.assertEqual(parsed["missing_fields"], ["vehicle_category"])
        _, row = await self.open_case(request_id)
        self.assertEqual(row["details"]["missing_fields"], parsed["missing_fields"])

    async def test_cl14_mixed_blocker_and_missing_fields(self):
        await self.reason_workflow({**INCOMPLETE, "raw_text": "Казань. После ДТП нужен эвакуатор."},
                                   True, escalate=True)

    async def test_no_candidate_control(self):
        request_id, _ = await self.intake(READY, status="parsed")
        status, body, state = await self.assign_and_read(request_id)
        self.assertEqual(status, 200, body)
        self.assertEqual(state["assignments"][0]["status"], "escalated")
        self.assertEqual(state["assignment_attempts"], [])
        self.assertEqual(state["sla_cases"][0]["violation_reason"], "no_eligible_contractors")
