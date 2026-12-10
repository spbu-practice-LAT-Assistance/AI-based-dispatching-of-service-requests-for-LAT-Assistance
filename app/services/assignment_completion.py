from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.assignment import Assignment, AssignmentStatus
from models.contractor import Contractor
from models.request import RequestStatus, ServiceRequest
from services.request_history import record_status_transition


class AssignmentCompletionError(Exception):
    """Базовая ошибка завершения назначения."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


class AssignmentCompletionNotFoundError(AssignmentCompletionError):
    def __init__(self) -> None:
        super().__init__("assignment_not_found", "Назначение не найдено")


class AssignmentCompletionConflictError(AssignmentCompletionError):
    def __init__(self, code: str = "assignment_invalid_status") -> None:
        super().__init__(code, f"Невозможно завершить назначение в текущем статусе ({code})")


@dataclass(frozen=True)
class AssignmentCompletionResult:
    """Результат завершения назначения для вызывающего сервиса (МС5)."""

    assignment_id: uuid.UUID
    request_id: uuid.UUID
    status: AssignmentStatus
    completed_at: datetime
    transitioned: bool


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


async def complete_assignment(
    session: AsyncSession,
    assignment_id: uuid.UUID,
    completed_at: datetime | None = None,
) -> AssignmentCompletionResult:
    """Переводит назначение и заявку в completed и освобождает ёмкость исполнителя.

    Работает в переданной транзакции без вызова commit().
    Идемпотентна: повторный вызов для статуса completed возвращает transitioned=False.
    """
    current_time = _utc_now(completed_at)

    assignment = await session.scalar(
        select(Assignment)
        .where(Assignment.id == assignment_id)
        .with_for_update()
    )
    if assignment is None:
        raise AssignmentCompletionNotFoundError()

    if assignment.status == AssignmentStatus.COMPLETED:
        return AssignmentCompletionResult(
            assignment_id=assignment.id,
            request_id=assignment.request_id,
            status=AssignmentStatus.COMPLETED,
            completed_at=assignment.completed_at or current_time,
            transitioned=False,
        )

    if assignment.status != AssignmentStatus.ASSIGNED:
        raise AssignmentCompletionConflictError(f"assignment_{assignment.status.value}")

    request = await session.scalar(
        select(ServiceRequest)
        .where(ServiceRequest.id == assignment.request_id)
        .with_for_update()
    )
    if request is not None:
        if request.status == RequestStatus.CANCELLED:
            raise AssignmentCompletionConflictError("request_cancelled")
        if request.status in (RequestStatus.ASSIGNED, RequestStatus.IN_PROGRESS):
            await record_status_transition(
                session,
                request,
                RequestStatus.COMPLETED,
                "assignment_completed",
            )
            request.resolved_at = current_time
        elif request.status == RequestStatus.COMPLETED and request.resolved_at is None:
            request.resolved_at = current_time

    assignment.status = AssignmentStatus.COMPLETED
    assignment.completed_at = current_time

    if assignment.assigned_contractor_id is not None:
        await session.execute(
            update(Contractor)
            .where(Contractor.id == assignment.assigned_contractor_id)
            .values(
                active_requests_count=func.greatest(
                    Contractor.active_requests_count - 1,
                    0,
                )
            )
        )

    await session.flush()

    return AssignmentCompletionResult(
        assignment_id=assignment.id,
        request_id=assignment.request_id,
        status=AssignmentStatus.COMPLETED,
        completed_at=current_time,
        transitioned=True,
    )