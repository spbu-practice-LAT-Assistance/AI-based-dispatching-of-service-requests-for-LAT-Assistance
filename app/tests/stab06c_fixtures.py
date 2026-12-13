"""Synthetic fixtures and committed read-back for STAB-06C."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import timedelta
import io
import json
import logging
import uuid
from unittest import skipUnless
from unittest.mock import patch

import httpx
from sqlalchemy import delete, event, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session, with_loader_criteria
from uvicorn.logging import DefaultFormatter

import test_module5_integration as integration
import test_request_processing as processing
from config import Settings
from models.assignment import Assignment, AssignmentAttempt, Recommendation
from models.contractor import Contractor
from models.dispatch_operation import DispatchOperation
from models.request import ServiceRequest
from models.sla_case import SlaCase
from nlp_config import NLPSettings
from routers.assignments import get_assignment_service
from services.assignment_service import AssignmentService
from services.dispatch_operations import database_now
from services.dispatch_recovery import DispatchRecovery
from services.module5_client import Module5ClientImpl

REQUESTS = "/api/v1/requests"
TIMEOUTS = "/api/v1/assignments/process-timeouts"
ESCALATIONS = "/api/v1/escalations"


def fields(obj, *names):
    return {name: getattr(obj, name) for name in names} if obj is not None else None


class RecordSink(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []
        self.stderr = io.StringIO()
        self.formatter = DefaultFormatter("%(levelprefix)s %(message)s", use_colors=False)

    def emit(self, record):
        rendered = self.formatter.format(record)
        self.records.append(dict(
            logger=record.name, level=record.levelname, template=record.msg,
            message=record.getMessage(), args=repr(record.args),
            exc_info=bool(record.exc_info), formatted=rendered,
        ))
        self.stderr.write(rendered + "\n")

    def hits(self, markers):
        channels = ("template", "message", "args", "formatted")
        return {
            marker: {channel: [row["logger"] for row in self.records if marker in row[channel]]
                     for channel in channels}
            for marker in markers
        }


@contextmanager
def logs():
    sink = RecordSink()
    loggers = [logging.getLogger(name) for name in
               ("main", "services.module5_client", "services.dispatch_recovery",
                "services.dispatch_operations", "services.assignment_service",
                "services.clarification", "services.sla", "uvicorn.error")]
    stdout, stderr = io.StringIO(), io.StringIO()
    sink.raw_stdout, sink.raw_stderr = stdout, stderr
    levels = [(logger, logger.level) for logger in loggers]
    for logger, _ in levels:
        logger.addHandler(sink)
        logger.setLevel(logging.INFO)
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            yield sink
    finally:
        for logger, level in levels:
            logger.removeHandler(sink)
            logger.setLevel(level)


@skipUnless(processing.DATABASE_URL, "STAB-07C diagnostic requires isolated PostgreSQL")
class DiagnosticFixture(processing.RequestProcessingPostgresFixture):
    add_contractor = integration.Module5IntegrationPostgresTest.add_contractor

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = Settings(_env_file=None, NLP_PROVIDER="mock", ROUTING_PROVIDER="mock")
        self.notifications = Module5ClientImpl()
        self.assignment = AssignmentService(self.sessions, module5_client=self.notifications, app_settings=self.config)
        self.enterContext(patch.object(integration.database, "async_session", self.sessions))
        self.enterContext(patch("routers.requests.settings", NLPSettings(_env_file=None, NLP_PROVIDER="mock")))
        self.enterContext(patch.dict(processing.app.dependency_overrides, {get_assignment_service: lambda: self.assignment}))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=processing.app, raise_app_exceptions=False),
            base_url="http://synthetic",
        ))

    def observe(self, case, **result):
        print("STAB06C_OBSERVATION " + json.dumps(
            dict(case=case, test_id=self.id(), **result), ensure_ascii=False, default=str
        ), flush=True)

    async def card(self, candidates=1, **overrides):
        contractor_ids = [str(uuid.uuid4()) for _ in range(candidates)]
        city = "Учебноград " + uuid.uuid4().hex[:12]
        request_ids = []
        self.addAsyncCleanup(self.remove_fixture, request_ids, contractor_ids)
        for index, contractor_id in enumerate(contractor_ids):
            await self.add_contractor(contractor_id, city=city, lat=55.1005 + index / 1000)
        payload = integration.parse_fixtures.ready_fields(
            city=city, location_lat=55.1, location_lon=37.2,
            destination_lat=55.12, destination_lon=37.23, **overrides,
        )
        created = await self.client.post(REQUESTS, json=payload)
        self.assertEqual(created.status_code, 201, created.text)
        request_id = uuid.UUID(created.json()["id"])
        request_ids.append(request_id)
        parsed = await self.client.post(f"{REQUESTS}/{request_id}/parse")
        self.assertEqual(parsed.status_code, 200, parsed.text)
        self.assertEqual(parsed.json()["status"], "parsed", parsed.text)
        return request_id, contractor_ids

    async def remove_fixture(self, request_ids, contractor_ids):
        async with self.sessions.begin() as db:
            for model in (Assignment, Recommendation, SlaCase, processing.RequestStatusHistory):
                await db.execute(delete(model).where(model.request_id.in_(request_ids)))
            await db.execute(delete(processing.ServiceRequest).where(processing.ServiceRequest.id.in_(request_ids)))
            await db.execute(delete(Contractor).where(Contractor.id.in_(contractor_ids)))

    async def committed(self, request_id, contractor_ids=()):
        async with self.sessions() as db:
            request = await db.get(processing.ServiceRequest, request_id)
            operation = await db.scalar(select(DispatchOperation).where(DispatchOperation.request_id == request_id))
            assignments = list(await db.scalars(select(Assignment).where(Assignment.request_id == request_id)))
            ids = [row.id for row in assignments]
            attempts = list(await db.scalars(select(AssignmentAttempt).where(
                AssignmentAttempt.assignment_id.in_(ids)
            ).order_by(AssignmentAttempt.attempt_order)))
            recommendations = list(await db.scalars(select(Recommendation).where(Recommendation.request_id == request_id)))
            sla = list(await db.scalars(select(SlaCase).where(SlaCase.request_id == request_id).order_by(SlaCase.id)))
            history = list(await db.scalars(select(processing.RequestStatusHistory).where(
                processing.RequestStatusHistory.request_id == request_id
            ).order_by(processing.RequestStatusHistory.sequence)))
            contractors = list(await db.scalars(select(Contractor).where(Contractor.id.in_(contractor_ids))))
            return dict(
                request=fields(request, "id", "status", "revision", "validated_revision", "assigned_contractor_id", "processing_error"),
                operation=fields(operation, "id", "request_revision", "status", "attempt_count", "owner_token",
                                 "lease_expires_at", "next_attempt_at", "deadline_at", "cascade_deadline_at",
                                 "last_error_code", "last_failure_code", "created_at", "updated_at", "completed_at"),
                assignments=[fields(row, "id", "status", "request_revision", "reservation_state",
                                    "assigned_contractor_id", "escalation_reason", "escalation_details",
                                    "window_expires_at", "current_attempt_order") for row in assignments],
                attempts=[fields(row, "id", "assignment_id", "status", "attempt_order", "contractor_id",
                                 "eta_to_pickup_seconds", "estimated_price", "expires_at", "reason") for row in attempts],
                recommendations=[fields(row, "id", "request_revision", "rules_version", "candidates") for row in recommendations],
                sla=[fields(row, "id", "request_id", "stage", "state", "violation_reason", "details",
                            "deadline", "escalated_at") for row in sla],
                history=[fields(row, "sequence", "from_status", "to_status", "revision", "reason_code") for row in history],
                capacity={row.id: row.active_requests_count for row in contractors},
            )

    async def expire_lease(self, request_id, *, budget=False):
        async with self.sessions.begin() as db:
            row = await db.scalar(select(DispatchOperation).where(
                DispatchOperation.request_id == request_id
            ).with_for_update())
            now = await database_now(db)
            due = now - timedelta(milliseconds=10)
            if budget:
                row.created_at = now - timedelta(seconds=50)
                row.deadline_at = now - timedelta(seconds=1)
                due = row.deadline_at
            self.assertEqual(row.status, "running")
            row.lease_expires_at = due

    def scoped_sessions(self, *criteria):
        # The full historical suite leaves synthetic rows for global workers.
        # Keep the real worker queries and constrain their inputs to this fixture.
        class FixtureSession(Session):
            pass

        @event.listens_for(FixtureSession, "do_orm_execute")
        def only_fixture_rows(execution):
            if execution.is_select:
                execution.statement = execution.statement.options(*criteria)

        return async_sessionmaker(self.engine, sync_session_class=FixtureSession, expire_on_commit=False)

    async def run_recovery(self, request_id):
        sessions = self.scoped_sessions(
            with_loader_criteria(DispatchOperation, DispatchOperation.request_id == request_id),
            with_loader_criteria(ServiceRequest, ServiceRequest.id == request_id),
        )
        await DispatchRecovery(sessions, self.config, self.assignment).run_cycle()

    def scope_timeouts(self, *request_ids):
        sessions = self.scoped_sessions(
            with_loader_criteria(Assignment, Assignment.request_id.in_(request_ids)),
        )
        return patch.object(self.assignment, "_sessions", sessions)

    async def open_offer(self, candidates=1, **kwargs):
        request_id, contractors = await self.card(candidates, **kwargs)
        assigned = await self.client.post(f"{REQUESTS}/{request_id}/assign")
        self.assertEqual(assigned.status_code, 200, assigned.text)
        return request_id, contractors, assigned.json()

    @staticmethod
    def transition_url(assignment, action):
        return f"/api/v1/assignments/{assignment['id']}/attempts/{assignment['attempts'][0]['id']}/{action}"

    def assert_claim_only(self, state):
        self.assertEqual(state["request"]["status"], "dispatching")
        self.assertEqual(state["operation"]["status"], "running")
        self.assertIsNotNone(state["operation"]["owner_token"])
        self.assertIsNotNone(state["operation"]["lease_expires_at"])
        for table in ("assignments", "attempts", "recommendations", "sla"):
            self.assertEqual(state[table], [])
        self.assertEqual(state["history"][-1]["reason_code"], "dispatch_started")
        self.assertTrue(all(count == 0 for count in state["capacity"].values()))
