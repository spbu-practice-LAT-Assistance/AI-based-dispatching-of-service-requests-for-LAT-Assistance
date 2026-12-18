"""Модуль 5: уточнение данных заявки у заказчика.

Неполная заявка (status = needs_clarification) ждёт недостающие сведения
от заказчика. Сервис уведомляет заказчика (в MVP канал доставки — журнал),
открывает SLA-случай ожидания ответа с дедлайном. По истечении дедлайна
уведомление повторяется ограниченное число раз, после чего случай
эскалируется оператору. Случаи уточнения помечены
violation_reason=NEEDS_CLARIFICATION на стадии ASSIGNMENT, поэтому общий
обработчик просрочки исполнения (sla.mark_overdue_violations) их пропускает.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.request import RequestStatus, ServiceRequest
from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason

logger = logging.getLogger(__name__)


def _log_clarification_request(
    request_id: Any,
    missing_fields: list[str],
    deadline: datetime,
    attempt: int,
    revision: int | None = None,
) -> None:
    logger.info(
        "МС5: запрос уточнения у заказчика attempt=%s request_id=%s revision=%s "
        "missing_fields=%s ответ_до=%s",
        attempt,
        request_id,
        revision if revision is not None else "?",
        missing_fields,
        deadline,
    )


async def _pending_requests(db: AsyncSession) -> list[ServiceRequest]:
    """Заявки, ожидающие уточнения, без случая ожидания по текущей ревизии.

    Исключаются заявки, по которым уже есть случай уточнения для текущей
    ревизии в любом состоянии, включая закрытый оператором: иначе после
    закрытия случая каждый цикл вотчера открывал бы новый случай, и
    оператор получал бы повторные пуши по одной заявке.
    """
    result = await db.scalars(
        select(ServiceRequest).where(ServiceRequest.status == RequestStatus.NEEDS_CLARIFICATION)
    )
    requests = list(result)
    if not requests:
        return []
    cases = await db.scalars(
        select(SlaCase).where(
            SlaCase.request_id.in_([request.id for request in requests]),
            SlaCase.violation_reason == SlaViolationReason.NEEDS_CLARIFICATION,
        )
    )
    handled_revisions: dict[Any, set] = {}
    for case in cases:
        revision = (getattr(case, "details", None) or {}).get("request_revision")
        handled_revisions.setdefault(case.request_id, set()).add(revision)
    return [
        request
        for request in requests
        if request.revision not in handled_revisions.get(request.id, set())
    ]


async def start_clarification_wait(
    db: AsyncSession,
    request: ServiceRequest,
    *,
    now: datetime,
    wait_seconds: float,
) -> SlaCase:
    """Уведомляет заказчика и открывает случай ожидания ответа."""
    deadline = now + timedelta(seconds=wait_seconds)
    missing = list(request.missing_fields or [])
    _log_clarification_request(request.id, missing, deadline, attempt=1, revision=request.revision)
    case = SlaCase(
        request_id=request.id,
        stage=SlaStage.ASSIGNMENT,
        state=SlaCaseState.OPEN,
        deadline=deadline,
        violation_reason=SlaViolationReason.NEEDS_CLARIFICATION,
        details={
            "missing_fields": missing,
            "request_revision": request.revision,
            "notice_count": 1,
            "last_notice_at": now.isoformat(),
        },
    )
    db.add(case)
    return case


async def process_pending(
    db: AsyncSession,
    now: datetime,
    wait_seconds: float,
) -> list[SlaCase]:
    """Открывает ожидание ответа по всем новым заявкам на уточнении."""
    started: list[SlaCase] = []
    for request in await _pending_requests(db):
        started.append(
            await start_clarification_wait(
                db, request, now=now, wait_seconds=wait_seconds
            )
        )
    return started


async def _overdue_clarifications(db: AsyncSession, now: datetime) -> list[SlaCase]:
    result = await db.scalars(
        select(SlaCase)
        .where(
            SlaCase.state == SlaCaseState.OPEN,
            SlaCase.violation_reason == SlaViolationReason.NEEDS_CLARIFICATION,
            SlaCase.deadline <= now,
        )
        .order_by(SlaCase.deadline)
    )
    return list(result)


async def _close_outdated_cases(db: AsyncSession, now: datetime) -> list[SlaCase]:
    """Закрывает случаи уточнения, по которым ответ уже не нужен.

    Случай теряет актуальность, если заявка больше не в статусе
    needs_clarification (дозаполнена или отменена) или ревизия заявки
    изменилась с момента открытия случая. Без этой чистки такой случай
    эскалировался бы оператору с ложным пушем. Возвращает закрытые
    случаи, чтобы вызывающий код мог закоммитить изменения.
    """
    result = await db.scalars(
        select(SlaCase).where(
            SlaCase.state.in_((SlaCaseState.OPEN, SlaCaseState.VIOLATED)),
            SlaCase.violation_reason == SlaViolationReason.NEEDS_CLARIFICATION,
        )
    )
    cases = list(result)
    if not cases:
        return []
    requests = await db.scalars(
        select(ServiceRequest).where(
            ServiceRequest.id.in_([case.request_id for case in cases])
        )
    )
    by_id = {request.id: request for request in requests}
    closed: list[SlaCase] = []
    for case in cases:
        request = by_id.get(case.request_id)
        case_revision = (case.details or {}).get("request_revision")
        outdated = (
            request is None
            or request.status != RequestStatus.NEEDS_CLARIFICATION
            or case_revision != request.revision
        )
        if not outdated:
            continue
        await db.execute(
            update(SlaCase)
            .where(SlaCase.id == case.id, SlaCase.state.in_((SlaCaseState.OPEN, SlaCaseState.VIOLATED)))
            .values(state=SlaCaseState.CLOSED)
        )
        case.state = SlaCaseState.CLOSED
        closed.append(case)
        logger.info(
            "МС5: случай уточнения закрыт как устаревший case_id=%s request_id=%s",
            case.id,
            case.request_id,
        )
    return closed


async def process_overdue(
    db: AsyncSession,
    *,
    now: datetime,
    wait_seconds: float,
    max_notices: int,
) -> dict[str, list[SlaCase]]:
    """Обрабатывает просроченные ожидания ответа заказчика.

    Сначала закрывает случаи, потерявшие актуальность: заявка больше не
    ждёт уточнения (дозаполнена и ушла дальше) или сменила ревизию.
    Пока счётчик уведомлений не исчерпан — повторяет уведомление и продлевает
    дедлайн ожидания. После исчерпания — переводит случай в ESCALATED
    (эскалация оператору). Захват случая атомарным условным UPDATE
    исключает двойную обработку при перезапуске или конкурентных обработчиках.
    Возвращает также случаи, закрытые чисткой устаревших (closed).
    """
    closed = await _close_outdated_cases(db, now)
    repeated: list[SlaCase] = []
    escalated: list[SlaCase] = []
    for case in await _overdue_clarifications(db, now):
        details = dict(case.details or {})
        notice_count = int(details.get("notice_count", 1))
        if notice_count < max_notices:
            new_deadline = now + timedelta(seconds=wait_seconds)
            details.update(
                notice_count=notice_count + 1,
                last_notice_at=now.isoformat(),
            )
            result = await db.execute(
                update(SlaCase)
                .where(SlaCase.id == case.id, SlaCase.state == SlaCaseState.OPEN)
                .values(deadline=new_deadline, details=details)
                .returning(SlaCase)
            )
            if result.scalar_one_or_none() is None:
                continue
            case.deadline = new_deadline
            case.details = details
            _log_clarification_request(
                case.request_id,
                list(details.get("missing_fields") or []),
                new_deadline,
                attempt=notice_count + 1,
            )
            repeated.append(case)
        else:
            result = await db.execute(
                update(SlaCase)
                .where(SlaCase.id == case.id, SlaCase.state == SlaCaseState.OPEN)
                .values(state=SlaCaseState.ESCALATED, escalated_at=now, details=details)
                .returning(SlaCase)
            )
            if result.scalar_one_or_none() is None:
                continue
            case.state = SlaCaseState.ESCALATED
            case.escalated_at = now
            case.details = details
            logger.warning(
                "МС5: эскалация оператору request_id=%s причина=%s "
                "notice_count=%s исходный_дедлайн=%s",
                case.request_id,
                SlaViolationReason.NEEDS_CLARIFICATION.value,
                notice_count,
                case.deadline,
            )
            escalated.append(case)
    return {"closed": closed, "repeated": repeated, "escalated": escalated}
