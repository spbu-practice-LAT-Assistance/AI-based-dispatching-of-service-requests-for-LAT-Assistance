"""МС2 получает полный ответ МС5 без редактирования карточки и повторного NLP."""
import logging
import uuid
from dataclasses import dataclass, field

from pydantic import ValidationError
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from config import Settings
from models.dispatch_operation import DispatchOperation
from models.request import RequestStatus, ServiceRequest
from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason
from schemas.assignment import OperatorAnswer, OperatorClarificationRequest, OperatorClarificationResponse
from schemas.request import ServiceRequestUpdate
from services import module5_client
from services.dispatch_operations import database_now, has_dispatch_records, lock_request, new_operation
from services.request_dispatch import (
    DispatchCode, DispatchConditions, DispatchError, DispatchSnapshot, build_dispatch_snapshot,
    check_dispatch_readiness, check_route_readiness,
)
from services.request_history import record_status_transition
from services.request_merge import MergeDiagnostics, MergeResult
from services.request_processing import request_readiness_values
from services.request_validation import validate_request_readiness

logger = logging.getLogger(__name__)
SOURCE = "operator_clarification"


@dataclass(frozen=True, kw_only=True)
class OperatorDispatchSnapshot(DispatchSnapshot):
    """Сохраняет и дополнительные ответы, например модель авто, вне схемы МС1."""

    operator_fields: dict = field(repr=False)


class RevisionConflict(Exception):
    """Случай устарел или ответ уже принят."""


class InvalidAnswer(Exception):
    """Передаём только пути ошибок, без значений из ответа."""

    def __init__(self, fields: list[str]):
        self.fields = fields


class AwaitingOperator(Exception):
    def __init__(self, result: OperatorClarificationResponse):
        self.result = result


def _cases(request_id: uuid.UUID, revision: int):
    return select(SlaCase).where(
        SlaCase.request_id == request_id,
        SlaCase.violation_reason == SlaViolationReason.NEEDS_CLARIFICATION,
        SlaCase.details.contains({"request_revision": revision, "source_reason": SOURCE}),
    )


async def _lock_ready(db: AsyncSession, request_id: uuid.UUID) -> ServiceRequest:
    request = await lock_request(db, request_id)
    if request is None:
        raise DispatchError(DispatchCode.NOT_FOUND)
    check_dispatch_readiness(request)
    if await has_dispatch_records(db, request_id, ignore_operator=True) or await db.scalar(
        select(exists().where(DispatchOperation.request_id == request_id))
    ):
        raise DispatchError(DispatchCode.ALREADY_STARTED)
    return request


async def request_operator_clarification(
    sessions: async_sessionmaker[AsyncSession], request_id: uuid.UUID,
    payload: OperatorClarificationRequest | None = None,
) -> OperatorClarificationResponse:
    async with sessions.begin() as db:
        request = await _lock_ready(db, request_id)
        if payload and payload.expected_revision != request.revision:
            raise RevisionConflict
        case = await db.scalar(_cases(request_id, request.revision).with_for_update())
        if case and case.state != SlaCaseState.ESCALATED:
            raise RevisionConflict
        previous = case.details if case else {}
        fields = list(previous.get("missing_fields", []))
        if payload:
            fields.extend(payload.fields)
        try:
            check_route_readiness(build_dispatch_snapshot(request))
        except DispatchError as exc:
            if exc.code != DispatchCode.ROUTE_GEOMETRY_REQUIRED:
                raise
            fields.extend(exc.paths)
        if not fields:
            raise RevisionConflict
        fields = list(dict.fromkeys(fields))
        comment = (payload.comment if payload else None) or previous.get("comment")
        if not comment and not payload and case is None:
            comment = "Уточните координаты маршрута и отправьте все поля одним ответом."
        details = dict(source_reason=SOURCE, request_revision=request.revision, missing_fields=fields, comment=comment)
        notify = details != previous
        if case is None:
            now = await database_now(db)
            case = SlaCase(
                request_id=request_id, state=SlaCaseState.ESCALATED, stage=SlaStage.ASSIGNMENT,
                violation_reason=SlaViolationReason.NEEDS_CLARIFICATION, deadline=now, escalated_at=now,
            )
            db.add(case)
        case.details = details
        await db.flush()
        result = OperatorClarificationResponse(
            request_id=request_id, request_revision=request.revision, case_id=case.id,
            missing_fields=fields, comment=comment,
        )
    if notify:
        try:
            async with sessions() as db:
                case = await db.scalar(select(SlaCase).join(ServiceRequest).where(
                    SlaCase.id == result.case_id, ServiceRequest.revision == result.request_revision,
                    ServiceRequest.status == RequestStatus.PARSED,
                ))
                if case and case.state == SlaCaseState.ESCALATED and case.details == details:
                    await module5_client.push_operator_case(db, case)
        except Exception:
            logger.warning("Не удалось уведомить оператора case_id=%s", result.case_id)
    return result


def _merge(request: ServiceRequest, values: dict) -> DispatchSnapshot:
    # Не меняем ORM-объект, его ревизию, результат NLP или источники полей МС1.
    updates = {}
    for path, value in values.items():
        if path.startswith("execution_conditions."):
            updates.setdefault("execution_conditions", {})[path.split(".", 1)[1]] = value
        else:
            updates[path] = value
    try:
        cleaned = ServiceRequestUpdate.model_validate(updates).model_dump(exclude_unset=True)
    except ValidationError as exc:
        raise InvalidAnswer([".".join(map(str, e["loc"])) for e in exc.errors()]) from None
    data = request_readiness_values(request)
    if "execution_conditions" in cleaned:
        cleaned["execution_conditions"] = {**data["execution_conditions"], **cleaned["execution_conditions"]}
    data.update(cleaned)
    sources = dict(request.field_sources)
    for path in values:
        sources[path] = {"source": "operator_confirmed", "revision": request.revision}
    merged = MergeResult(
        values=data, field_sources=sources, conflicts=request.conflicts or [],
        diagnostics=MergeDiagnostics((), (), (), (), (), (), ()), input_revision=request.revision,
    )
    readiness = validate_request_readiness(merged, revision=request.revision)
    if not readiness.ready or data["service_type"] != "towing":
        raise InvalidAnswer(readiness.missing_fields or list(values))
    snapshot = OperatorDispatchSnapshot(
        id=request.id, revision=request.revision, validated_revision=request.validated_revision,
        status=RequestStatus.DISPATCHING, service_type=data["service_type"],
        operator_fields=values.copy(),
        **{key: data[key] for key in (
            "city", "location_address", "destination_address", "vehicle_category",
            "location_lat", "location_lon", "destination_lat", "destination_lon",
        )},
        execution_conditions=DispatchConditions(
            wheels_locked=data["execution_conditions"]["wheels_locked"],
            access_restricted=data["execution_conditions"]["access_restricted"],
            details=data["execution_conditions"].get("details"),
        ),
        equipment_requirements=tuple(data["equipment_requirements"] or ()),
    )
    check_route_readiness(snapshot)
    return snapshot


async def operator_snapshot(db: AsyncSession, request: ServiceRequest) -> DispatchSnapshot:
    """Повторно применяем тот же ответ при восстановлении и последующих офферах."""
    case = await db.scalar(_cases(request.id, request.revision).where(SlaCase.state == SlaCaseState.RESOLVED))
    return _merge(request, case.details["answers"]) if case else build_dispatch_snapshot(request)


async def claim_answer(
    db: AsyncSession, case_id: uuid.UUID, answer: OperatorAnswer, token: uuid.UUID, settings: Settings,
) -> DispatchSnapshot:
    request_id = await db.scalar(select(SlaCase.request_id).where(SlaCase.id == case_id))
    if request_id is None:
        raise DispatchError(DispatchCode.NOT_FOUND)
    # Единый порядок блокировок: заявка, затем случай МС5.
    request = await _lock_ready(db, request_id)
    case = await db.scalar(_cases(request_id, request.revision).where(SlaCase.id == case_id).with_for_update())
    if not case or case.state != SlaCaseState.ESCALATED:
        raise RevisionConflict
    required = set(case.details["missing_fields"])
    invalid = required.symmetric_difference(answer.values)
    for key, value in answer.values.items():
        if (value is None or isinstance(value, dict)
                or isinstance(value, str) and (not value.strip() or "\x00" in value)
                or isinstance(value, list) and not value):
            invalid.add(key)
    if invalid:
        raise InvalidAnswer(sorted(invalid))
    snapshot = _merge(request, answer.values)
    now = await database_now(db)
    case.details = {**case.details, "answers": answer.values}
    case.state = SlaCaseState.RESOLVED
    case.closed_at = now
    db.add(new_operation(request, token, now, now, settings))
    await record_status_transition(db, request, RequestStatus.DISPATCHING, "dispatch_started")
    await db.flush()
    return snapshot
