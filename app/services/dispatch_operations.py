"""Хранение lease и переходов операции под блокировкой заявки."""

import logging
import uuid
from datetime import datetime, timedelta

from sqlalchemy import String, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import Settings
from models.assignment import Assignment, Recommendation
from models.dispatch_operation import DispatchOperation, DispatchOperationStatus as State
from models.request import ServiceRequest
from models.sla_case import SlaCase, SlaCaseState, SlaViolationReason

logger = logging.getLogger(__name__)
ACTIVE_STATES = (State.RUNNING, State.PENDING)


async def database_now(db: AsyncSession) -> datetime:
    # Время транзакции могло устареть, пока SELECT FOR UPDATE ожидал блокировку.
    return await db.scalar(select(func.clock_timestamp()))


async def lock_request(db: AsyncSession, request_id: uuid.UUID) -> ServiceRequest | None:
    return await db.scalar(select(ServiceRequest).where(ServiceRequest.id == request_id).with_for_update())


async def lock_operation(db: AsyncSession, request_id: uuid.UUID, revision: int) -> DispatchOperation | None:
    # Вызывающий код уже держит блокировку заявки.
    return await db.scalar(select(DispatchOperation).where(
        DispatchOperation.request_id == request_id, DispatchOperation.request_revision == revision,
    ).with_for_update())


async def bound_lock_wait(db: AsyncSession, settings: Settings) -> None:
    await db.scalar(select(func.set_config(
        "lock_timeout", f"{settings.DISPATCH_FINALIZATION_RESERVE_SECONDS * 1000}ms", True,
    )))


async def has_dispatch_records(db: AsyncSession, request_id: uuid.UUID, *, ignore_operator: bool = False) -> bool:
    blocking = SlaCase.violation_reason.is_distinct_from(SlaViolationReason.NEEDS_CLARIFICATION)
    if not ignore_operator:
        # Даже если есть координаты, нельзя обойти запрос других полей через /assign.
        revision = select(ServiceRequest.revision).where(ServiceRequest.id == request_id).scalar_subquery()
        blocking = blocking | (
            (SlaCase.state == SlaCaseState.ESCALATED)
            & (SlaCase.details["source_reason"].astext == "operator_clarification")
            & (SlaCase.details["request_revision"].astext == revision.cast(String))
        )
    return bool(await db.scalar(select(
        exists().where(Assignment.request_id == request_id)
        | exists().where(Recommendation.request_id == request_id)
        | exists().where(SlaCase.request_id == request_id, blocking)
    )))


async def existing_result(
    db: AsyncSession, request_id: uuid.UUID, revision: int,
) -> tuple[uuid.UUID | None, str | None]:
    # Не блокируем существующие назначения. Действующий каскад может держать их
    # блокировку и ожидать строку заявки. Успешная сверка не изменяет назначение.
    rows = (await db.execute(select(Assignment.id, Assignment.request_revision).where(
        Assignment.request_id == request_id,
    ).limit(2))).all()
    if len(rows) == 1 and rows[0].request_revision == revision:
        return rows[0].id, None
    if rows or await has_dispatch_records(db, request_id):
        return None, "result_ambiguous"
    return None, None


def acquire(operation: DispatchOperation, token: uuid.UUID, now: datetime, settings: Settings) -> None:
    operation.status = State.RUNNING
    operation.owner_token = token
    operation.lease_expires_at = min(operation.deadline_at, now + timedelta(seconds=settings.DISPATCH_LEASE_SECONDS))
    operation.next_attempt_at = None
    operation.attempt_count += 1
    operation.updated_at = now


def new_operation(
    request: ServiceRequest, token: uuid.UUID, started_at: datetime, now: datetime, settings: Settings,
) -> DispatchOperation:
    operation = DispatchOperation(
        request_id=request.id, request_revision=request.revision, attempt_count=0,
        created_at=started_at, deadline_at=started_at + timedelta(seconds=settings.dispatch_budget_seconds),
        cascade_deadline_at=started_at + timedelta(seconds=settings.SELECTION_WINDOW_TIMEOUT_SECONDS),
    )
    acquire(operation, token, now, settings)
    return operation


def owns(operation: DispatchOperation | None, token: uuid.UUID, now: datetime) -> bool:
    return (
        operation is not None and operation.status == State.RUNNING and operation.owner_token == token
        and now < operation.lease_expires_at and now < operation.deadline_at
    )


def preparation_remaining(operation: DispatchOperation, now: datetime, settings: Settings) -> float:
    return (operation.deadline_at - now).total_seconds() - settings.DISPATCH_FINALIZATION_RESERVE_SECONDS


def finish(operation: DispatchOperation, state: State, now: datetime, code: str | None = None) -> None:
    operation.status = state
    operation.owner_token = None
    operation.lease_expires_at = None
    operation.next_attempt_at = None
    operation.completed_at = now
    operation.updated_at = now
    operation.last_error_code = code


def schedule_retry(operation: DispatchOperation, now: datetime, retry_at: datetime, code: str) -> None:
    operation.status = State.PENDING
    operation.owner_token = None
    operation.lease_expires_at = None
    operation.next_attempt_at = retry_at
    operation.updated_at = now
    operation.last_error_code = code


def log_transition(operation: DispatchOperation, transition: str) -> None:
    logger.info(
        "dispatch transition=%s operation_id=%s request_id=%s revision=%s attempt=%s code=%s",
        transition, operation.id, operation.request_id, operation.request_revision,
        operation.attempt_count, operation.last_error_code,
    )
