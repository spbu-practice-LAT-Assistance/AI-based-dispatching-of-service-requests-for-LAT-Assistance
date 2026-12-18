"""Модуль 5: контроль SLA по контракту SlaServiceProtocol с модулем 2.

Модуль 2 владеет порогами (DISPATCH_SLA_WINDOW_SECONDS, DISPATCH_ATTEMPT_TIMEOUT_SECONDS)
и передаёт дедлайны с событиями. Этот модуль хранит SlaCase и жизненный цикл
контроля. Дедлайн хранится в базе, поэтому контроль восстанавливается
после перезапуска приложения без таймеров в памяти.
"""

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import String, exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.request import ServiceRequest
from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason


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


async def _latest_open_case(db: AsyncSession, request_id: UUID) -> SlaCase | None:
    result = await db.scalars(
        select(SlaCase)
        .where(SlaCase.request_id == request_id, SlaCase.state == SlaCaseState.OPEN)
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
) -> SlaCase:
    """Фиксирует начало контроля срока: дедлайн передаёт модуль 2.

    Повторный вызов для той же заявки возвращает уже открытый случай
    вместо создания дубликата. Параметр details позволяет сохранить
    контекст контроля (например, согласованную стоимость заказа)
    в деталях случая; у уже открытого случая детали не меняются.
    """
    existing = await _latest_open_case(db, request_id)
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
    case = await _latest_open_case(db, request_id)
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
        request_id=request_id,
        stage=stage,
        state=SlaCaseState.ESCALATED,
        deadline=deadline,
        violation_reason=reason,
        details=details,
        escalated_at=now,
    )
    db.add(case)
    # flush, чтобы case.id был доступен до коммита транзакции модуля 2:
    # пуш оператору и журналирование случая используют идентификатор сразу.
    await db.flush()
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


async def mark_overdue_violations(db: AsyncSession, now: datetime) -> list[SlaCase]:
    """Фиксирует просрочку открытых случаев ровно один раз (модуль 5).

    Перевод OPEN -> VIOLATED выполняется атомарным условным UPDATE:
    при гонке с завершением услуги (/complete) нарушение фиксирует только
    тот обработчик, который первым сменил состояние; проигравший запрос
    получает ноль строк и ничего не записывает. Исходный дедлайн
    сохраняется, повторная обработка просроченного случая невозможна,
    потому что выборка берёт только OPEN-случаи. Случаи ожидания ответа
    заказчика (violation_reason задан на открытом случае) не трогаются:
    ими занимается services.clarification. Нарушенный случай получает
    причину execution_overdue и доступен оператору в очереди эскалаций
    (ручной разбор, без автоматической отмены назначения). Коммит остаётся
    на вызывающей стороне. Граница согласована с модулем 2: нарушение
    фиксируется строго после дедлайна.
    """
    result = await db.scalars(
        select(SlaCase)
        .where(
            SlaCase.state == SlaCaseState.OPEN,
            SlaCase.violation_reason.is_(None),
            SlaCase.deadline < now,
        )
        .order_by(SlaCase.deadline)
    )
    cases = list(result)
    violated: list[SlaCase] = []
    for case in cases:
        result = await db.execute(
            update(SlaCase)
            .where(SlaCase.id == case.id, SlaCase.state == SlaCaseState.OPEN)
            .values(
                state=SlaCaseState.VIOLATED,
                violation_reason=SlaViolationReason.EXECUTION_OVERDUE,
            )
            .returning(SlaCase)
        )
        updated = result.scalar_one_or_none()
        if updated is not None:
            updated.state = SlaCaseState.VIOLATED
            updated.violation_reason = SlaViolationReason.EXECUTION_OVERDUE
            violated.append(updated)
    return violated


def deadline_met(case: SlaCase, completed_at: datetime) -> bool:
    """Срок прибытия соблюдён, если завершение не позже дедлайна (включительно)."""
    return completed_at <= case.deadline


async def complete_execution(
    db: AsyncSession,
    request_id: UUID,
    completed_at: datetime,
) -> SlaCase:
    """Закрывает контроль исполнения при завершении заявки исполнителем.

    Просрочка не отменяет назначение. Сохраняем исходный дедлайн и
    violation_reason, чтобы учесть нарушение при расчёте рейтинга.
    """
    result = await db.scalars(
        select(SlaCase)
        .where(
            SlaCase.request_id == request_id,
            SlaCase.stage == SlaStage.EXECUTION,
        )
        .order_by(SlaCase.created_at.desc())
        .limit(1)
        .with_for_update()
    )
    case = result.first()
    # Оператор уже обработал просрочку. Сохраняем время закрытия эскалации.
    # Роутер отдельно проверяет, что назначение ещё активно.
    if (case is not None and case.state == SlaCaseState.CLOSED
            and case.violation_reason == SlaViolationReason.EXECUTION_OVERDUE):
        return case
    if case is None or case.state not in (SlaCaseState.OPEN, SlaCaseState.VIOLATED):
        raise LookupError(f"Нет открытого контроля исполнения для заявки {request_id}")
    case.state = SlaCaseState.RESOLVED
    case.closed_at = completed_at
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
    hide_pending_clarification: bool = True,
) -> list[SlaCase]:
    """Очередь SLA-случаев для оператора, срочные (по дедлайну) первыми.

    Случай ожидания ответа заказчика (needs_clarification в состоянии OPEN)
    в очередь не попадает: он появляется у оператора одновременно с пушем,
    при эскалации по дедлайну. До этого момента заявку дозаполняет заказчик.
    Скрытие отключается для явного запроса состояния (история, отладка).
    """
    query = select(SlaCase).order_by(SlaCase.deadline).limit(limit)
    if states:
        query = query.where(SlaCase.state.in_(states))
    if hide_pending_clarification:
        # После изменения ревизии оператор не должен отвечать на старую карточку.
        current_revision = exists().where(
            ServiceRequest.id == SlaCase.request_id,
            ServiceRequest.revision.cast(String) == SlaCase.details["request_revision"].astext,
        )
        query = query.where(
            SlaCase.details["source_reason"].astext.is_distinct_from("operator_clarification") | current_revision,
            ~(
                (SlaCase.violation_reason == SlaViolationReason.NEEDS_CLARIFICATION)
                & (SlaCase.state == SlaCaseState.OPEN)
            )
        )
    result = await db.scalars(query)
    return list(result)


async def resolve_case(db: AsyncSession, case_id: UUID, *, now: datetime) -> SlaCase | None:
    """Закрывает случай оператором (состояние CLOSED).

    Активные случаи (OPEN, VIOLATED, ESCALATED) закрываются однократно;
    уже закрытые (CLOSED, RESOLVED) не меняются. Возвращает закрытый случай
    либо None, если случай не найден или уже закрыт — различие решает
    вызывающая сторона отдельной выборкой. Коммит на вызывающей стороне.
    """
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
