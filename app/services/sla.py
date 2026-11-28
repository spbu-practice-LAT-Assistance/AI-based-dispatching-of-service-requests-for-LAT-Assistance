"""Модуль 5: контроль сроков ответа и назначения заявки (SLA).

Дедлайн хранится в поле SlaCase.deadline, поэтому контроль не зависит
от состояния процесса: после перезапуска приложения просроченные случаи
выбираются из базы заново.
"""

from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import Settings
from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason


def utcnow() -> datetime:
    """Текущее время в UTC."""
    return datetime.now(timezone.utc)


def deadline_for(stage: SlaStage, now: datetime, settings: Settings) -> datetime:
    """Дедлайн этапа по конфигурации: ответ исполнителя или общее окно назначения."""
    timeout = (
        settings.SLA_RESPONSE_TIMEOUT_SECONDS
        if stage == SlaStage.RESPONSE
        else settings.SLA_ASSIGNMENT_WINDOW_SECONDS
    )
    return now + timedelta(seconds=timeout)


def is_overdue(case: SlaCase, now: datetime) -> bool:
    """Срок нарушен, если текущее время достигло дедлайна (включительно)."""
    return now >= case.deadline


async def open_case(
    db: AsyncSession,
    request_id: UUID,
    stage: SlaStage,
    now: datetime,
    settings: Settings,
) -> SlaCase:
    """Открывает SLA-случай для этапа заявки (событие от модуля 2)."""
    case = SlaCase(
        request_id=request_id,
        stage=stage,
        state=SlaCaseState.OPEN,
        deadline=deadline_for(stage, now, settings),
    )
    db.add(case)
    return case


async def fetch_overdue_cases(db: AsyncSession, now: datetime) -> list[SlaCase]:
    """Возвращает открытые случаи с наступившим дедлайном.

    Выборка из базы после перезапуска восстанавливает контроль
    над всеми незакрытыми таймерами.
    """
    result = await db.scalars(
        select(SlaCase)
        .where(
            SlaCase.state == SlaCaseState.OPEN,
            SlaCase.deadline <= now,
        )
        .order_by(SlaCase.deadline)
    )
    return list(result)


def violate(case: SlaCase, reason: SlaViolationReason) -> None:
    """Фиксирует нарушение: состояние violated с причиной отклонения."""
    if case.state != SlaCaseState.OPEN:
        raise ValueError(f"Нарушение фиксируется только для открытого случая, получено: {case.state.value}")
    case.state = SlaCaseState.VIOLATED
    case.violation_reason = reason


def escalate(case: SlaCase, now: datetime) -> None:
    """Переводит нарушенный случай в эскалацию (повторный подбор или оператор)."""
    if case.state != SlaCaseState.VIOLATED:
        raise ValueError(f"Эскалация возможна только после нарушения, получено: {case.state.value}")
    if case.violation_reason is None:
        raise ValueError("Эскалация без причины отклонения запрещена")
    case.state = SlaCaseState.ESCALATED
    case.escalated_at = now


def resolve(case: SlaCase, now: datetime) -> None:
    """Закрывает случай без нарушения: заявка назначена в пределах срока."""
    if case.state != SlaCaseState.OPEN:
        raise ValueError(f"Закрытие возможно только для открытого случая, получено: {case.state.value}")
    case.state = SlaCaseState.RESOLVED
    case.closed_at = now
