"""Модуль 5: контроль SLA по контракту SlaServiceProtocol с модулем 2.

Модуль 2 владеет порогами (DISPATCH_SLA_WINDOW_SECONDS, DISPATCH_ATTEMPT_TIMEOUT_SECONDS)
и передаёт дедлайны с событиями. Этот модуль хранит SlaCase и жизненный цикл
контроля. Дедлайн хранится в базе, поэтому контроль восстанавливается
после перезапуска приложения без таймеров в памяти.
"""

import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason
from services.dispatch_operations import lock_request
from services.worker_items import is_local_database_failure

logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    """Текущее время в UTC."""
    return datetime.now(timezone.utc)


def is_overdue(case: SlaCase, now: datetime) -> bool:
    """Срок нарушен, только если текущее время строго больше дедлайна.

    Дедлайн включителен для завершения (completed_at == deadline ещё
    соблюдает срок, см. deadline_met), поэтому фиксация нарушения —
    строгое неравенство.
    """
    return now > case.deadline


async def _latest_open_case(
    db: AsyncSession, request_id: UUID, stage: SlaStage, *criteria: ColumnElement[bool],
) -> SlaCase | None:
    result = await db.scalars(
        select(SlaCase)
        .where(
            SlaCase.request_id == request_id,
            SlaCase.stage == stage,
            SlaCase.state == SlaCaseState.OPEN,
            SlaCase.violation_reason.is_distinct_from(SlaViolationReason.NEEDS_CLARIFICATION),
            *criteria,
        )
        .order_by(SlaCase.created_at.desc())
        .limit(1)
    )
    return result.first()


async def start_control(
    db: AsyncSession,
    request_id: UUID,
    stage: SlaStage,
    deadline: datetime,
    details: dict[str, Any] | None = None,
    *,
    assignment_id: UUID | None = None,
) -> SlaCase:
    """Открывает контроль этапа с дедлайном от модуля 2.

    Повторный запуск того же этапа и контекста исполнения сохраняет
    существующие детали и срок. Назначение передаётся событием МС2.
    """
    criteria = [SlaCase.violation_reason.is_(None)]
    if stage == SlaStage.EXECUTION:
        assigned = str(assignment_id) if assignment_id is not None else None
        criteria.append(SlaCase.details["assignment_id"].astext.is_not_distinct_from(assigned))
        if assigned is not None:
            details = {**(details or {}), "assignment_id": assigned}
    existing = await _latest_open_case(db, request_id, stage, *criteria)
    if existing is not None:
        return existing
    case = SlaCase(
        request_id=request_id,
        stage=stage,
        state=SlaCaseState.OPEN,
        deadline=deadline,
        details=details,
    )
    db.add(case)
    return case


async def close_control(db: AsyncSession, request_id: UUID, now: datetime) -> SlaCase:
    """Закрывает контроль при успешном назначении без нарушения."""
    case = await _latest_open_case(db, request_id, SlaStage.ASSIGNMENT)
    if case is None:
        raise LookupError(f"Нет открытого SLA-случая для заявки {request_id}")
    case.state = SlaCaseState.RESOLVED
    case.closed_at = now
    return case


async def register_escalation(
    db: AsyncSession,
    request_id: UUID,
    stage: SlaStage,
    deadline: datetime,
    reason: SlaViolationReason,
    details: dict[str, Any] | None,
    now: datetime,
) -> SlaCase:
    """Регистрирует эскалацию SlaCase по контракту с модулем 2.

    Повторная регистрация с той же причиной возвращает существующий
    случай вместо создания дубликата.
    """
    result = await db.scalars(
        select(SlaCase)
        .where(
            SlaCase.request_id == request_id,
            SlaCase.violation_reason == reason,
            SlaCase.state == SlaCaseState.ESCALATED,
        )
        .limit(1)
    )
    existing = result.first()
    if existing is not None:
        return existing
    case = SlaCase(
        id=uuid4(),
        request_id=request_id,
        stage=stage,
        state=SlaCaseState.ESCALATED,
        deadline=deadline,
        violation_reason=reason,
        details=details,
        escalated_at=now,
    )
    db.add(case)
    return case


async def fetch_overdue_cases(db: AsyncSession, now: datetime) -> list[SlaCase]:
    """Возвращает открытые случаи с наступившим дедлайном (строго после).

    Выборка из базы после перезапуска восстанавливает контроль
    над всеми незакрытыми таймерами. Граница согласована с модулем 2:
    completed_at == deadline ещё соблюдает срок, нарушение — после дедлайна.
    """
    result = await db.scalars(
        select(SlaCase)
        .where(
            SlaCase.state == SlaCaseState.OPEN,
            SlaCase.deadline < now,
        )
        .order_by(SlaCase.deadline)
    )
    return list(result)


def _execution_overdue(now: datetime) -> tuple[ColumnElement[bool], ...]:
    return (
        SlaCase.stage == SlaStage.EXECUTION,
        SlaCase.state == SlaCaseState.OPEN,
        SlaCase.violation_reason.is_(None),
        SlaCase.deadline < now,
    )


async def _execution_overdue_ids(db: AsyncSession, now: datetime) -> list[UUID]:
    return list(await db.scalars(
        select(SlaCase.id).where(*_execution_overdue(now)).order_by(SlaCase.deadline, SlaCase.id)
    ))


async def _mark_execution_overdue(db: AsyncSession, case_id: UUID, now: datetime) -> SlaCase | None:
    result = await db.execute(
        update(SlaCase)
        .where(SlaCase.id == case_id, *_execution_overdue(now))
        .values(
            state=SlaCaseState.VIOLATED,
            violation_reason=SlaViolationReason.EXECUTION_OVERDUE,
        )
        .returning(SlaCase)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def mark_overdue_violations(db: AsyncSession, now: datetime) -> list[SlaCase]:
    """Фиксирует просрочку исполнения в транзакции вызывающей стороны."""
    cases = await db.scalars(
        select(SlaCase).where(*_execution_overdue(now)).order_by(SlaCase.deadline, SlaCase.id)
    )
    violated = []
    for case in cases:
        updated = await _mark_execution_overdue(db, case.id, now)
        if updated is not None:
            updated.state = SlaCaseState.VIOLATED
            updated.violation_reason = SlaViolationReason.EXECUTION_OVERDUE
            violated.append(updated)
    return violated


async def process_execution_overdue(
    sessions: async_sessionmaker[AsyncSession], now: datetime,
) -> list[UUID]:
    """Фиксирует просрочку исполнения в отдельной транзакции каждого случая."""
    async with sessions() as db:
        case_ids = await _execution_overdue_ids(db, now)

    violated = []
    for case_id in case_ids:
        try:
            async with sessions.begin() as db:
                updated = await _mark_execution_overdue(db, case_id, now)
        except DBAPIError as exc:
            if not is_local_database_failure(exc):
                raise
            logger.error("execution_sla_overdue failed category=database case_id=%s", case_id)
            continue
        if updated is not None:
            violated.append(case_id)
    return violated


def deadline_met(case: SlaCase, completed_at: datetime) -> bool:
    """Срок прибытия соблюдён, если завершение не позже дедлайна (включительно)."""
    return completed_at <= case.deadline


async def complete_execution(
    db: AsyncSession,
    request_id: UUID,
    assignment_id: UUID,
    completed_at: datetime,
) -> SlaCase:
    """Закрывает единственный открытый контроль конкретного назначения."""
    context = (
        SlaCase.request_id == request_id,
        SlaCase.stage == SlaStage.EXECUTION,
        SlaCase.details["assignment_id"].astext == str(assignment_id),
    )
    ids = (await db.scalars(select(SlaCase.id).where(
        *context,
        SlaCase.violation_reason.is_(None)
        | (SlaCase.violation_reason == SlaViolationReason.EXECUTION_OVERDUE),
    ).limit(2))).all()
    if len(ids) != 1:
        raise LookupError("execution_sla_unavailable")

    case = (await db.execute(
        update(SlaCase)
        .where(
            SlaCase.id == ids[0],
            *context,
            SlaCase.violation_reason.is_(None),
            SlaCase.state == SlaCaseState.OPEN,
        )
        .values(state=SlaCaseState.RESOLVED, closed_at=completed_at)
        .returning(SlaCase)
        .execution_options(synchronize_session=False, populate_existing=True)
    )).scalar_one_or_none()
    if case is None:
        raise LookupError("execution_sla_unavailable")
    return case


# --- Очередь эскалаций для оператора (интерфейс модуля 5) ---


async def fetch_case(db: AsyncSession, case_id: UUID) -> SlaCase | None:
    """Возвращает случай по идентификатору."""
    result = await db.scalars(select(SlaCase).where(SlaCase.id == case_id))
    return result.first()


async def fetch_case_queue(
    db: AsyncSession,
    *,
    states: list[SlaCaseState] | None = None,
    limit: int = 100,
) -> list[SlaCase]:
    """Очередь SLA-случаев для оператора, срочные (по дедлайну) первыми."""
    query = select(SlaCase).order_by(SlaCase.deadline).limit(limit)
    if states:
        query = query.where(SlaCase.state.in_(states))
    result = await db.scalars(query)
    return list(result)


async def resolve_case(db: AsyncSession, case_id: UUID, *, now: datetime) -> SlaCase | None:
    """Закрывает случай оператором (состояние CLOSED).

    Активные случаи (OPEN, VIOLATED, ESCALATED) закрываются однократно;
    уже закрытые (CLOSED, RESOLVED) не меняются. Возвращает закрытый случай
    либо None, если случай не найден или уже закрыт — различие решает
    вызывающая сторона отдельной выборкой. Коммит на вызывающей стороне.
    """
    request_id = await db.scalar(select(SlaCase.request_id).where(
        SlaCase.id == case_id,
        SlaCase.violation_reason == SlaViolationReason.NEEDS_CLARIFICATION,
    ))
    if request_id is not None:
        # Claim и watcher используют тот же порядок request → SLA.
        await lock_request(db, request_id)

    result = await db.execute(
        update(SlaCase)
        .where(
            SlaCase.id == case_id,
            SlaCase.state.not_in([SlaCaseState.CLOSED, SlaCaseState.RESOLVED]),
        )
        .values(state=SlaCaseState.CLOSED, closed_at=now)
        .returning(SlaCase)
    )
    case = result.scalar_one_or_none()
    if case is None:
        return None
    case.state = SlaCaseState.CLOSED
    case.closed_at = now
    return case
