"""Модуль 5: ожидание уточнения по проверенной ревизии заявки."""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta
from typing import get_args
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import String, cast, exists, func, literal, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.request import RequestStatus, ServiceRequest
from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason
from schemas.parse_storage import StoredParseResult
from schemas.request_readiness import BlockingReason, ReadinessPath
from services.dispatch_operations import lock_request
from services.worker_items import is_local_database_failure

logger = logging.getLogger(__name__)
_CLARIFICATION = SlaViolationReason.NEEDS_CLARIFICATION
_REVISION = SlaCase.details["request_revision"]
_BLOCKING_REASONS = TypeAdapter(list[BlockingReason])
_MISSING_PATHS = frozenset((*get_args(ReadinessPath), "pickup_location", "destination_location"))


def _is_revision(revision):
    if isinstance(revision, int):
        revision = literal(revision)
    return (func.jsonb_typeof(_REVISION) == "number") & (_REVISION.astext == cast(revision, String))


def _safe_missing_fields(fields: object) -> list[str]:
    if not isinstance(fields, list):
        return []
    return [field for field in fields if isinstance(field, str) and field in _MISSING_PATHS]


def _snapshot_blockers(request: ServiceRequest) -> list[dict]:
    try:
        stored = StoredParseResult.model_validate(request.parsed_data)
    except ValidationError:
        return []
    if stored.readiness.checked_revision != request.revision or stored.readiness.ready:
        return []
    return [reason.model_dump(mode="json") for reason in stored.readiness.blocking_reasons]


def _log_clarification_request(
    request_id: UUID,
    details: dict,
    deadline: datetime,
    attempt: int,
    revision: int,
) -> None:
    logger.info(
        "МС5: запрос уточнения у заказчика attempt=%s request_id=%s revision=%s "
        "missing_fields=%s blocking_reasons=%s ответ_до=%s",
        attempt, request_id, revision, _safe_missing_fields(details.get("missing_fields")),
        details.get("blocking_reasons", []), deadline,
    )


async def _pending_requests(db: AsyncSession) -> dict[UUID, int]:
    """Ревизии-кандидаты, которые начальное чтение считает неполными."""
    has_cycle = exists().where(
        SlaCase.request_id == ServiceRequest.id,
        SlaCase.violation_reason == _CLARIFICATION,
        _is_revision(ServiceRequest.revision),
    )
    rows = await db.execute(
        select(ServiceRequest.id, ServiceRequest.revision).where(
            ServiceRequest.status == RequestStatus.NEEDS_CLARIFICATION,
            ServiceRequest.validated_revision == ServiceRequest.revision,
            ~has_cycle,
        )
    )
    return {row.id: row.revision for row in rows}


def _start_clarification_wait(
    db: AsyncSession,
    request: ServiceRequest,
    *,
    now: datetime,
    wait_seconds: float,
) -> SlaCase:
    """Вызывается под блокировкой заявки после проверки отсутствия цикла."""
    deadline = now + timedelta(seconds=wait_seconds)
    case = SlaCase(
        request_id=request.id,
        stage=SlaStage.ASSIGNMENT,
        state=SlaCaseState.OPEN,
        deadline=deadline,
        violation_reason=_CLARIFICATION,
        details={
            "missing_fields": _safe_missing_fields(request.missing_fields),
            "blocking_reasons": _snapshot_blockers(request),
            "request_revision": request.revision,
            "notice_count": 1,
            "last_notice_at": now.isoformat(),
            "initial_deadline": deadline.isoformat(),
        },
    )
    db.add(case)
    _log_clarification_request(request.id, case.details, deadline, attempt=1, revision=request.revision)
    return case


async def _overdue_clarifications(db: AsyncSession, now: datetime) -> dict[UUID, set[UUID]]:
    rows = await db.execute(
        select(SlaCase.request_id, SlaCase.id).where(
            SlaCase.state == SlaCaseState.OPEN,
            SlaCase.violation_reason == _CLARIFICATION,
            SlaCase.deadline <= now,
        )
    )
    candidates = defaultdict(set)
    for row in rows:
        candidates[row.request_id].add(row.id)
    return dict(candidates)


async def close_superseded_cases(
    db: AsyncSession, request_id: UUID, revision: int, *, now: datetime,
) -> None:
    """Закрывает известные прежние OPEN циклы в транзакции PATCH."""
    rows = await db.scalars(
        select(SlaCase).where(
            SlaCase.request_id == request_id,
            SlaCase.violation_reason == _CLARIFICATION,
            SlaCase.stage == SlaStage.ASSIGNMENT,
            SlaCase.state == SlaCaseState.OPEN,
        ).execution_options(populate_existing=True)
    )
    for case in rows:
        details = case.details
        old_revision = details.get("request_revision") if isinstance(details, dict) else None
        if type(old_revision) is int and 0 < old_revision < revision:
            case.state = SlaCaseState.CLOSED
            case.closed_at = now
            case.details = {**details, "closure_reason": "revision_superseded"}


async def has_unresolved_escalation(db: AsyncSession, request_id: UUID) -> bool:
    return bool(await db.scalar(select(exists().where(
        SlaCase.request_id == request_id,
        SlaCase.violation_reason == _CLARIFICATION,
        SlaCase.state == SlaCaseState.ESCALATED,
    ))))


async def _advance_case(
    db: AsyncSession, case: SlaCase, *, now: datetime, wait_seconds: float, max_notices: int,
) -> SlaCase | None:
    details = dict(case.details)
    notice_count = details.get("notice_count", 1)
    if type(notice_count) is not int or notice_count < 1:
        return None

    transition = update(SlaCase).where(
        SlaCase.id == case.id,
        SlaCase.state == SlaCaseState.OPEN,
        SlaCase.deadline == case.deadline,
        SlaCase.deadline <= now,
        SlaCase.details == case.details,
    )
    # Строка заявки заблокирована, revision проверена при чтении цикла.
    if notice_count < max_notices:
        deadline = now + timedelta(seconds=wait_seconds)
        details.update(notice_count=notice_count + 1, last_notice_at=now.isoformat())
        transition = transition.values(deadline=deadline, details=details)
    else:
        transition = transition.values(state=SlaCaseState.ESCALATED, escalated_at=now)

    result = await db.execute(transition.returning(SlaCase).execution_options(populate_existing=True))
    updated = result.scalar_one_or_none()
    if updated is None:
        return None
    # Исторические JSONB-строки не участвуют в публичном контракте МС1.
    # Валидируем только проекцию для журнала, сохраняя исходные details.
    try:
        reasons = _BLOCKING_REASONS.validate_python(details.get("blocking_reasons", []))
    except ValidationError:
        reasons = []
    safe_reasons = [reason.model_dump(mode="json") for reason in reasons]
    if updated.state == SlaCaseState.OPEN:
        _log_clarification_request(
            updated.request_id, {**details, "blocking_reasons": safe_reasons}, updated.deadline,
            attempt=notice_count + 1, revision=details["request_revision"],
        )
    else:
        logger.warning(
            "МС5: эскалация оператору request_id=%s причина=%s revision=%s "
            "missing_fields=%s blocking_reasons=%s notice_count=%s дедлайн=%s",
            updated.request_id, _CLARIFICATION.value, details["request_revision"],
            _safe_missing_fields(details.get("missing_fields")), safe_reasons, notice_count, updated.deadline,
        )
    return updated


async def _process_candidate(
    db: AsyncSession,
    request_id: UUID,
    pending_revision: int | None,
    overdue_cases: set[UUID],
    *,
    now: datetime,
    wait_seconds: float,
    max_notices: int,
) -> tuple[str, SlaCase] | None:
    request = await lock_request(db, request_id)
    if (
        request is None or request.status != RequestStatus.NEEDS_CLARIFICATION
        or request.validated_revision != request.revision
    ):
        return None

    cases = list(await db.scalars(
        select(SlaCase).where(
            SlaCase.request_id == request_id,
            SlaCase.violation_reason == _CLARIFICATION,
            _is_revision(request.revision),
        ).limit(2).execution_options(populate_existing=True)
    ))
    if not cases and pending_revision == request.revision:
        return "started", _start_clarification_wait(db, request, now=now, wait_seconds=wait_seconds)
    if len(cases) != 1:
        # При историческом дубле решение о reconciliation принимает оператор.
        return None
    case, = cases
    if case.id not in overdue_cases or case.state != SlaCaseState.OPEN or case.deadline > now:
        return None
    updated = await _advance_case(db, case, now=now, wait_seconds=wait_seconds, max_notices=max_notices)
    if updated is None:
        return None
    return ("repeated" if updated.state == SlaCaseState.OPEN else "escalated"), updated


async def _process_candidates(
    db: AsyncSession,
    pending: dict[UUID, int],
    overdue: dict[UUID, set[UUID]],
    *,
    now: datetime,
    wait_seconds: float,
    max_notices: int,
) -> tuple[list[SlaCase], dict[str, list[SlaCase]]]:
    results: dict[str, list[SlaCase]] = {"started": [], "repeated": [], "escalated": []}
    request_ids = pending.keys() | overdue.keys()
    if request_ids:
        await db.scalar(select(func.set_config("lock_timeout", "3000ms", True)))
    for request_id in sorted(request_ids):
        outcome = await _process_candidate(
            db, request_id, pending.get(request_id), overdue.get(request_id, set()),
            now=now, wait_seconds=wait_seconds, max_notices=max_notices,
        )
        if outcome is not None:
            transition, case = outcome
            results[transition].append(case)
    return results.pop("started"), results


async def process_pending(db: AsyncSession, now: datetime, wait_seconds: float) -> list[SlaCase]:
    started, _ = await _process_candidates(
        db, await _pending_requests(db), {}, now=now, wait_seconds=wait_seconds, max_notices=0,
    )
    return started


async def process_overdue(
    db: AsyncSession, *, now: datetime, wait_seconds: float, max_notices: int,
) -> dict[str, list[SlaCase]]:
    _, outcome = await _process_candidates(
        db, {}, await _overdue_clarifications(db, now),
        now=now, wait_seconds=wait_seconds, max_notices=max_notices,
    )
    return outcome


async def process_clarifications(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime, wait_seconds: float, max_notices: int,
) -> tuple[list[SlaCase], dict[str, list[SlaCase]]]:
    """Оркестрирует проход watcher с отдельной транзакцией на заявку."""
    async with sessions() as db:
        pending = await _pending_requests(db)
        overdue = await _overdue_clarifications(db, now)

    results: dict[str, list[SlaCase]] = {"started": [], "repeated": [], "escalated": []}
    for request_id in sorted(pending.keys() | overdue.keys()):
        try:
            async with sessions.begin() as db:
                await db.scalar(select(func.set_config("lock_timeout", "3000ms", True)))
                outcome = await _process_candidate(
                    db, request_id, pending.get(request_id), overdue.get(request_id, set()),
                    now=now, wait_seconds=wait_seconds, max_notices=max_notices,
                )
        except DBAPIError as exc:
            if not is_local_database_failure(exc):
                raise
            logger.error("clarification failed category=database request_id=%s", request_id)
            continue
        if outcome is not None:
            transition, case = outcome
            results[transition].append(case)
    return results.pop("started"), results
