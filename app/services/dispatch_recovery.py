"""Опрос устойчивых операций и консервативная сверка старых заявок."""

import asyncio
import logging
import uuid

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from config import Settings
from models.assignment import Assignment, AssignmentStatus, AttemptStatus, Recommendation
from models.dispatch_operation import DispatchOperation, DispatchOperationStatus as State
from models.request import RequestStatus, ServiceRequest
from models.request_history import RequestStatusHistory
from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason
from services.assignment_service import AssignmentService
from services.dispatch_operations import (
    ACTIVE_STATES, bound_lock_wait, database_now, existing_result, finish, lock_request, log_transition,
)
from services.request_history import record_status_transition

logger = logging.getLogger(__name__)
_POLL_SECONDS = 1.0
_BATCH_SIZE = 8


class DispatchRecovery:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], settings: Settings, service: AssignmentService,
    ) -> None:
        self._sessions = sessions
        self._settings = settings
        self._service = service

    async def run(self) -> None:
        while True:
            try:
                await self.run_cycle()
            except Exception as exc:
                logger.warning("dispatch recovery cycle interrupted error_type=%s", type(exc).__name__)
            await asyncio.sleep(_POLL_SECONDS)

    async def run_cycle(self) -> None:
        async with self._sessions() as db:
            due_at = func.coalesce(DispatchOperation.lease_expires_at, DispatchOperation.next_attempt_at)
            due = (await db.execute(select(DispatchOperation.request_id, DispatchOperation.request_revision).where(
                DispatchOperation.status.in_(ACTIVE_STATES), due_at <= func.statement_timestamp(),
            ).order_by(due_at, DispatchOperation.id).limit(_BATCH_SIZE))).all()
            legacy = (await db.scalars(select(ServiceRequest.id).where(
                ServiceRequest.status == RequestStatus.DISPATCHING,
                ~exists().where(DispatchOperation.request_id == ServiceRequest.id),
            ).order_by(ServiceRequest.id).limit(_BATCH_SIZE))).all()

        async with asyncio.TaskGroup() as group:
            for request_id, revision in due:
                group.create_task(self._recover_one(request_id, revision))
            for request_id in legacy:
                group.create_task(self._recover_one(request_id, None))

    async def _recover_one(self, request_id: uuid.UUID, revision: int | None) -> None:
        try:
            if revision is None:
                await self.reconcile_legacy(request_id)
            else:
                await self._service.recover_dispatch(request_id, revision)
        except Exception as exc:
            logger.warning("dispatch recovery interrupted request_id=%s revision=%s error_type=%s", request_id, revision, type(exc).__name__)

    async def reconcile_legacy(self, request_id: uuid.UUID) -> None:
        async with self._sessions.begin() as db:
            await bound_lock_wait(db, self._settings)
            request = await lock_request(db, request_id)
            if request is None or request.status != RequestStatus.DISPATCHING or await db.scalar(select(
                exists().where(DispatchOperation.request_id == request_id),
            )):
                return

            last_event = await db.scalar(select(RequestStatusHistory).where(
                RequestStatusHistory.request_id == request_id,
            ).order_by(RequestStatusHistory.sequence.desc()).limit(1))
            code, assignment = await self._legacy_result(db, request, last_event)
            now = await database_now(db)
            operation = DispatchOperation(
                request_id=request.id, request_revision=request.revision, attempt_count=0,
                created_at=now,
            )
            state = State.MANUAL_REVIEW if code else State.COMPLETED
            finish(operation, state, now, code)
            db.add(operation)
            if assignment is not None and assignment.status == AssignmentStatus.ESCALATED:
                await record_status_transition(db, request, RequestStatus.ESCALATED, "dispatch_legacy_result_reconciled")
            await db.flush()
            log_transition(operation, "legacy_reconciled" if code is None else "legacy_manual_review")

    async def _legacy_result(
        self, db: AsyncSession, request: ServiceRequest, last_event: RequestStatusHistory | None,
    ) -> tuple[str | None, Assignment | None]:
        if (
            request.revision <= 0 or request.validated_revision != request.revision
            or (last_event and last_event.revision != request.revision)
        ):
            return "legacy_revision_mismatch", None
        if (
            last_event is None or last_event.from_status != RequestStatus.PARSED
            or last_event.to_status != RequestStatus.DISPATCHING or last_event.reason_code != "dispatch_started"
        ):
            return "legacy_claim_unverified", None
        result_id, ambiguity = await existing_result(db, request.id, request.revision)
        if ambiguity:
            return "legacy_result_ambiguous", None
        if result_id is None:
            # В старом пути окно рассчитывалось до claim и не сохранялось до INSERT назначения.
            return "legacy_deadline_unknown", None

        assignment = await db.scalar(select(Assignment).where(Assignment.id == result_id).options(
            selectinload(Assignment.attempts),
        ))
        recommendations = (await db.execute(select(Recommendation.id, Recommendation.request_revision).where(
            Recommendation.request_id == request.id,
        ).limit(2))).all()
        expected_recommendations = [(assignment.recommendation_id, request.revision)] if assignment.recommendation_id else []
        sla_records = (await db.execute(select(SlaCase.stage, SlaCase.state, SlaCase.details).where(
            SlaCase.request_id == request.id,
            SlaCase.violation_reason.is_distinct_from(SlaViolationReason.NEEDS_CLARIFICATION),
        ))).all()
        inconsistent_sla = any(
            assignment.status != AssignmentStatus.ESCALATED or stage != SlaStage.ASSIGNMENT
            or state != SlaCaseState.ESCALATED or not isinstance(details, dict)
            or details.get("assignment_id") != str(assignment.id) or details.get("request_revision") != request.revision
            for stage, state, details in sla_records
        )
        offered = [attempt for attempt in assignment.attempts if attempt.status == AttemptStatus.OFFERED]
        accepted = any(attempt.status == AttemptStatus.ACCEPTED for attempt in assignment.attempts)
        ordered = [attempt.attempt_order for attempt in assignment.attempts] == list(range(1, assignment.current_attempt_order + 1))
        if (
            recommendations != expected_recommendations or not ordered or accepted or inconsistent_sla
            or request.assigned_contractor_id is not None or assignment.assigned_contractor_id is not None
            or assignment.window_started_at > last_event.changed_at
            or assignment.window_expires_at <= assignment.window_started_at
        ):
            return "legacy_result_ambiguous", None
        if assignment.status == AssignmentStatus.SEARCHING and assignment.recommendation_id and len(offered) == 1:
            if offered[0].attempt_order == assignment.current_attempt_order:
                return None, assignment
        if assignment.status == AssignmentStatus.ESCALATED and assignment.completed_at is not None and not offered:
            return None, assignment
        return "legacy_result_ambiguous", None
