from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.assignment import Assignment, AssignmentAttempt, AssignmentStatus, AttemptStatus, ReservationState
from models.contractor import Contractor
from models.request import RequestStatus, ServiceRequest
from services.contractor_identity import assignment_contractor_uuid
from services.dispatch_operations import lock_request
from services.request_history import record_status_transition


class AssignmentCompletionConflictError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class CompletionContext:
    request: ServiceRequest
    assignment: Assignment
    contractor: Contractor
    accepted_attempt_timestamps: tuple[datetime, datetime] | None = None


async def lock_completion_context(db: AsyncSession, request_id: uuid.UUID) -> CompletionContext:
    """Выбирает назначение актуальной ревизии под блокировкой заявки."""
    request = await lock_request(db, request_id)
    if request is None or request.status not in (RequestStatus.ASSIGNED, RequestStatus.IN_PROGRESS):
        raise AssignmentCompletionConflictError("request_invalid_completion_status")

    assignments = (await db.scalars(
        select(Assignment)
        .where(Assignment.request_id == request.id, Assignment.request_revision == request.revision)
        .limit(2)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).all()
    if len(assignments) != 1 or assignments[0].status != AssignmentStatus.ASSIGNED:
        raise AssignmentCompletionConflictError("assignment_invalid_completion_context")

    assignment = assignments[0]
    contractor_id = assignment_contractor_uuid(assignment.assigned_contractor_id)
    if contractor_id is None or request.assigned_contractor_id != contractor_id:
        raise AssignmentCompletionConflictError("assignment_contractor_mismatch")

    contractor = await db.scalar(
        select(Contractor).where(Contractor.id == assignment.assigned_contractor_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if contractor is None:
        raise AssignmentCompletionConflictError("assignment_contractor_mismatch")
    attempts = (await db.scalars(
        select(AssignmentAttempt)
        .where(AssignmentAttempt.assignment_id == assignment.id, AssignmentAttempt.status == AttemptStatus.ACCEPTED)
        .limit(2)
        .execution_options(populate_existing=True)
    )).all()
    timestamps = None
    if len(attempts) == 1:
        attempt = attempts[0]
        if (
            attempt.contractor_id == contractor.id
            and attempt.attempt_order == assignment.current_attempt_order
            and attempt.offered_at is not None
            and attempt.responded_at is not None
            and attempt.offered_at <= attempt.responded_at
        ):
            timestamps = attempt.offered_at, attempt.responded_at
    return CompletionContext(request, assignment, contractor, timestamps)


async def complete_assignment(
    db: AsyncSession, context: CompletionContext, completed_at: datetime,
) -> None:
    """Завершает заблокированные заявку и назначение в транзакции вызывающего кода."""
    request, assignment, contractor = context.request, context.assignment, context.contractor
    if assignment.reservation_state == ReservationState.RESERVED:
        if contractor.active_requests_count <= 0:
            raise AssignmentCompletionConflictError("reservation_count_inconsistent")
        contractor.active_requests_count -= 1
        assignment.reservation_state = ReservationState.RELEASED

    await record_status_transition(db, request, RequestStatus.COMPLETED, "assignment_completed")
    request.resolved_at = completed_at
    assignment.status = AssignmentStatus.COMPLETED
    assignment.completed_at = completed_at

    await db.flush()
