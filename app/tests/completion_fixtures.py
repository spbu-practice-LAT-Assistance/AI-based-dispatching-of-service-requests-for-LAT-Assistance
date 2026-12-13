"""Isolated committed-state and transaction instrumentation for STAB-06B."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
import json
from unittest.mock import patch
from uuid import UUID, uuid4

from sqlalchemy import delete, event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import test_request_processing as fixtures
from test_clarification_lifecycle_integration import API, READY, ClarificationFixture

from models.assignment import Assignment, AssignmentAttempt, Recommendation
from models.contractor import Contractor, ContractorOrder, ContractorRating
from models.dispatch_operation import DispatchOperation
from models.request import RequestStatus, ServiceRequest
from models.sla_case import SlaCase, SlaCaseState, SlaStage
from services import sla
from services.request_history import record_status_transition


HISTORY = fixtures.RequestStatusHistory
TIMEOUT = 15


class InjectedFailure(RuntimeError):
    """Diagnostic exception raised after a real production boundary."""


def table_of(statement):
    table = getattr(statement, "table", None)
    if table is None and getattr(statement, "is_select", False):
        tables = statement.get_final_froms()
        table = tables[0] if len(tables) == 1 else None
    return getattr(table, "name", None)


class ObservedSession(AsyncSession):
    """Pause only before a call or after SQLAlchemy has returned its real result."""
    async def execute(self, statement, *args, **kwargs):
        table = table_of(statement)
        if getattr(statement, "is_update", False) and table:
            await self.observe(f"{table}:before-update", self)
            result = await super().execute(statement, *args, **kwargs)
            await self.observe(f"{table}:after-update", self)
            return result
        return await super().execute(statement, *args, **kwargs)

    async def scalar(self, statement, *args, **kwargs):
        table = table_of(statement)
        if table in ("service_requests", "contractors"):
            await self.observe(f"{table}:before-scalar", self)
        return await super().scalar(statement, *args, **kwargs)

    async def scalars(self, statement, *args, **kwargs):
        table = table_of(statement)
        if table in ("sla_cases", "assignments"):
            await self.observe(f"{table}:before-select", self)
            result = await super().scalars(statement, *args, **kwargs)
            await self.observe(f"{table}:after-select", self)
            return result
        return await super().scalars(statement, *args, **kwargs)

    async def commit(self):
        await self.observe("before-commit", self)
        await super().commit()
        await self.observe("after-commit", self)

    async def rollback(self):
        await self.observe("before-rollback", self)
        await super().rollback()
        await self.observe("after-rollback", self)


class Barrier:
    def __init__(self):
        self.reached = asyncio.Event()
        self.resume = asyncio.Event()
        self.pid = None


class CompletionFixture(ClarificationFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.actor = ContextVar("completion_actor", default=None)
        self.completion_clock = ContextVar("completion_clock", default=None)
        self.barriers = {}
        self.fault = None
        self.faults_reached = []
        self.sql_errors = []
        self.rating_calls = []
        engine = create_async_engine(self.url, hide_parameters=True, poolclass=NullPool)
        self.addAsyncCleanup(engine.dispose)
        session_class = type("ScenarioSession", (ObservedSession,), {"observe": staticmethod(self.observe)})
        self.writes = async_sessionmaker(engine, class_=session_class, expire_on_commit=False)
        self.enterContext(patch("routers.sla.utcnow", side_effect=lambda: self.completion_clock.get() or sla.utcnow()))
        # Keep production get_db and its commit/rollback. Change only its injected factory.
        self.enterContext(patch("database.async_session", self.writes))
        self.enterContext(patch.object(self.dispatch, "_sessions", self.writes))

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def capture(conn, cursor, statement, params, context, many):
            actor = self.actor.get()
            if actor:
                sql = " ".join(statement.split())
                self.publish("sql_trace", actor, sql)
                if sql.lower().startswith("update contractors set "):
                    self.fault_at(actor, "contractors:before-update")

        @event.listens_for(engine.sync_engine, "handle_error")
        def capture_error(context):
            actor = self.actor.get()
            original = context.original_exception
            if actor:
                sqlstate = getattr(original, "sqlstate", None)
                self.sql_errors.append((actor, sqlstate))
                self.publish("sql_error", actor, {"sqlstate": sqlstate,
                                                 "exception": type(original).__name__})

        @event.listens_for(engine.sync_engine, "after_cursor_execute")
        def after_sql(conn, cursor, statement, params, context, many):
            actor = self.actor.get()
            if not actor:
                return
            sql = " ".join(statement.lower().split())
            if sql.startswith("update contractors set "):
                self.fault_at(actor, "contractors:after-update")
            if sql.startswith("update assignments set ") and "reservation_state" in sql:
                self.fault_at(actor, "assignment-reservation-write")
            if sql.startswith(("insert into contractor_ratings ", "update contractor_ratings ")):
                self.fault_at(actor, "rating-write")
            if sql.startswith("insert into contractor_orders "):
                self.fault_at(actor, "order-insert")

        # A trace-free observer forwards to the original rating method.
        from services.contractor_rating import ContractorRatingService
        original = ContractorRatingService.record_closed_order

        async def record(service, **kwargs):
            actor = self.actor.get()
            self.rating_calls.append((actor, kwargs))
            self.publish("rating_call", actor, kwargs)
            return await original(service, **kwargs)

        self.enterContext(patch.object(ContractorRatingService, "record_closed_order", record))

    def publish(self, event_type, label, value):
        print("STAB06B_OBSERVATION " + json.dumps(
            {"test_id": self.id(), "type": event_type, "label": label, "value": value},
            ensure_ascii=False, default=str,
        ), flush=True)

    async def assert_clean(self):
        async with self.readers() as db:
            tables = (ServiceRequest, HISTORY, SlaCase, DispatchOperation, Assignment,
                      AssignmentAttempt, Recommendation, Contractor, ContractorOrder, ContractorRating)
            counts = {model.__tablename__: await db.scalar(select(func.count()).select_from(model))
                      for model in tables}
        self.publish("sql", "isolated contour counts", counts)
        self.assertFalse(any(counts.values()), counts)

    async def cleanup_rows(self):
        async with self.sessions.begin() as db:
            await db.execute(delete(ContractorOrder).where(
                ContractorOrder.contractor_id.in_(self.contractor_ids),
                ContractorOrder.order_id.in_(str(i) for i in self.request_ids),
            ))
            await db.execute(delete(ContractorRating).where(ContractorRating.contractor_id.in_(self.contractor_ids)))
        await super().cleanup_rows()

    async def rows(self, request_id, label):
        async with self.readers() as db:
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            result = {"reader_pid": await db.scalar(select(func.pg_backend_pid())),
                      "database_now": await db.scalar(select(func.clock_timestamp()))}
            assignments = select(Assignment.id).where(Assignment.request_id == request_id)
            for model, predicate in (
                (ServiceRequest, ServiceRequest.id == request_id),
                (HISTORY, HISTORY.request_id == request_id),
                (Assignment, Assignment.request_id == request_id),
                (AssignmentAttempt, AssignmentAttempt.assignment_id.in_(assignments)),
                (SlaCase, SlaCase.request_id == request_id),
                (DispatchOperation, DispatchOperation.request_id == request_id),
                (Contractor, Contractor.id.in_(self.contractor_ids)),
                (ContractorOrder, ContractorOrder.order_id == str(request_id)),
                (ContractorRating, ContractorRating.contractor_id.in_(self.contractor_ids)),
            ):
                pk = list(model.__table__.primary_key)
                records = (await db.execute(select(model.__table__).where(predicate).order_by(*pk))).mappings()
                result[model.__tablename__] = [dict(record) for record in records]
        self.publish("sql", label, result)
        return result

    @staticmethod
    def persisted(result):
        return {key: value for key, value in result.items() if key not in {"reader_pid", "database_now"}}

    @staticmethod
    def execution(result):
        return [row for row in result["sla_cases"] if row["stage"] == "execution"]

    async def offer(self, *, revised=False):
        if revised:
            request_id, _ = await self.intake()
            await self.repair(request_id)
        else:
            request_id, _ = await self.intake(READY, status="parsed")
        await self.assign(request_id, expected=200)
        offered = await self.rows(request_id, "committed offer")
        assignment, = offered["assignments"]
        attempt, = offered["assignment_attempts"]
        self.assertEqual((assignment["status"], attempt["status"]), ("searching", "offered"))
        self.assertGreater(attempt["eta_to_pickup_seconds"], 0)
        return request_id, assignment, attempt

    async def accepted(self, *, no_eta=False, revised=False):
        request_id, assignment, attempt = await self.offer(revised=revised)
        if no_eta:
            # This nullable persisted offer is the DTO boundary for accept.
            # The normal Module3RankingClient cannot produce a ranked candidate without approach ETA.
            async with self.sessions.begin() as db:
                row = await db.get(AssignmentAttempt, attempt["id"])
                row.eta_to_pickup_seconds = None
        await self.http("POST", self.accept_path(assignment, attempt), expected=200, label="accept offer")
        accepted = await self.rows(request_id, "committed accept")
        self.assertEqual(accepted["assignments"][0]["status"], "assigned")
        self.assertEqual(accepted["assignments"][0]["reservation_state"], "reserved")
        self.assertEqual(accepted["assignment_attempts"][0]["status"], "accepted")
        self.assertEqual(accepted["service_requests"][0]["status"], "assigned")
        if no_eta:
            self.assertIsNone(accepted["service_requests"][0]["estimated_arrival_minutes"])
            self.assertEqual(self.execution(accepted), [])
        else:
            execution, = self.execution(accepted)
            assigned_at = accepted["assignments"][0]["completed_at"]
            eta = accepted["service_requests"][0]["estimated_arrival_minutes"]
            self.assertEqual(execution["details"]["assignment_id"], str(assignment["id"]))
            self.assertEqual(execution["deadline"], assigned_at + timedelta(minutes=eta))
        return request_id, accepted

    @staticmethod
    def accept_path(assignment, attempt):
        return f"/api/v1/assignments/{assignment['id']}/attempts/{attempt['id']}/accept"

    @contextmanager
    def acting(self, actor):
        token = self.actor.set(actor)
        try:
            yield
        finally:
            self.actor.reset(token)

    def pause(self, actor, boundary):
        gate = self.barriers[actor, boundary] = Barrier()
        return gate

    def fault_at(self, actor, boundary):
        if self.fault == (actor, boundary):
            self.faults_reached.append((actor, boundary))
            self.publish("fault", actor, boundary)
            raise InjectedFailure(boundary)

    async def observe(self, boundary, session):
        actor = self.actor.get()
        if not actor:
            return
        self.fault_at(actor, boundary)
        gate = self.barriers.get((actor, boundary))
        if gate is not None:
            # This is the transaction's physical PID. No ORM flush occurs for the text query.
            gate.pid = await session.scalar(text("SELECT pg_backend_pid()"))
            self.publish("barrier", actor, {"boundary": boundary, "pid": gate.pid})
            gate.reached.set()
            await asyncio.wait_for(gate.resume.wait(), TIMEOUT)
        if boundary in ("after-commit", "after-rollback"):
            self.publish("transaction", actor, boundary)

    @contextmanager
    def completion_at(self, actor, now):
        with self.acting(actor):
            token = self.completion_clock.set(now)
            try:
                self.publish("clock", actor, {"effective_now": now})
                yield
            finally:
                self.completion_clock.reset(token)

    async def complete(self, request_id, now, *, actor="complete"):
        with self.completion_at(actor, now):
            return await self.http("POST", f"{API}/{request_id}/complete", label=actor)

    async def overdue(self, now, *, actor="watcher"):
        with self.acting(actor):
            async with self.writes() as db:
                try:
                    ids = [row.id for row in await sla.mark_overdue_violations(db, now)]
                    if ids:
                        await db.commit()
                    else:
                        await db.rollback()
                except Exception:
                    await db.rollback()
                    raise
            self.publish("watcher", actor, {"effective_now": now, "violated_ids": ids})
        return ids

    async def operator(self, sla_id, *, actor="operator"):
        with self.acting(actor):
            return await self.http("POST", f"/api/v1/escalations/{sla_id}/resolve", label=actor)

    async def legacy_assignment(self, request_id, source, contractor, *, revision=None, status="assigned"):
        """Persist a pre-reservation-era row with no fabricated offer/accept event."""
        async with self.sessions.begin() as db:
            row = Assignment(
                request_id=request_id, request_revision=revision if revision is not None else source["request_revision"],
                status=status, assigned_contractor_id=contractor, window_started_at=source["window_started_at"],
                window_expires_at=source["window_expires_at"], completed_at=source["completed_at"],
            )
            db.add(row)
            await db.flush()
            return row.id

    async def historical_request(self, contractor, *, status=RequestStatus.ASSIGNED):
        request_id, _ = await self.intake(READY, status="parsed")
        async with self.sessions.begin() as db:
            row = await db.get(ServiceRequest, request_id, with_for_update=True)
            row.assigned_contractor_id = UUID(contractor)
            await record_status_transition(db, row, status, "stab06b_controlled_historical_state")
        return request_id

    async def extra_sla(self, request_id, deadline, *, assignment_id=None, created_at=None, **fields):
        async with self.sessions.begin() as db:
            row = SlaCase(
                request_id=request_id, stage=SlaStage.EXECUTION, state=SlaCaseState.OPEN,
                deadline=deadline, details={"assignment_id": str(assignment_id)} if assignment_id else {},
            )
            if created_at is not None:
                row.created_at = created_at
            for key, value in fields.items():
                setattr(row, key, value)
            db.add(row)
            await db.flush()
            return row.id

    def assert_completed(self, before, after, assignment, contractor, now, *, met=True, count=0):
        self.assertEqual(after["service_requests"][0]["status"], "completed")
        self.assertEqual(after["service_requests"][0]["resolved_at"], now)
        selected, = (row for row in after["assignments"] if row["id"] == assignment["id"])
        self.assertEqual((selected["status"], selected["completed_at"]), ("completed", now))
        expected_reservation = "released" if assignment["reservation_state"] == "reserved" else assignment["reservation_state"]
        self.assertEqual(selected["reservation_state"], expected_reservation)
        self.assertEqual(after["assignment_attempts"], before["assignment_attempts"])
        worker, = (row for row in after["contractors"] if row["id"] == contractor)
        self.assertEqual(worker["active_requests_count"], count)
        order, = after["contractor_orders"]
        self.assertEqual((order["contractor_id"], order["completed_at"], order["successful"], order["deadline_met"]),
                         (contractor, now, True, met))
        self.assertIn(contractor, [row["contractor_id"] for row in after["contractor_ratings"]])
        transitions = [r for r in after["request_status_history"] if r["reason_code"] == "assignment_completed"]
        self.assertEqual(len(transitions), 1)
