from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from routers.assignments import get_assignment_service
import database
from config import settings
from database import get_db
from models import Customer
from models.request import Priority, RequestStatus, ServiceRequest, SourceChannel
from schemas.assignment import AssignmentResponse
from schemas.request import (
    PriorityEnum,
    RequestStatusEnum,
    ServiceRequestCreate,
    ServiceRequestListResponse,
    ServiceRequestResponse,
    ServiceRequestUpdate,
    SourceChannelEnum,
)
from services.nlp import NLPConfigurationError, NLPInvalidResult, NLPProviderUnavailable, NLPTimeout
from services.assignment_service import AssignmentService
from services.clarification import close_superseded_cases
from services.sla import utcnow
from services.request_dispatch import DispatchCode, DispatchError
from services.request_extraction import extract_request_nlp
from services.request_history import record_status_transition
from services.request_intake import (
    ConfirmedInputConflict, clear_validation, prepare_input_changes, structured_sources,
)
from services.request_processing import (
    InvalidFieldSource, ProcessingAttemptConflict, ProcessingFailure, ProcessingRequestNotFound, ProcessingResultInvalid,
    ProcessingStorageUnavailable, RequestProcessingService,
)

router = APIRouter(prefix="/api/v1/requests", tags=["Заявки"])

EDITABLE_STATUSES = frozenset({
    RequestStatus.NEW, RequestStatus.NEEDS_CLARIFICATION, RequestStatus.PROCESSING_ERROR, RequestStatus.PARSED,
})
CANCELLABLE_STATUSES = EDITABLE_STATUSES | {RequestStatus.PARSING}
REGISTRATION_FIELDS = (
    "raw_text", "service_type", "issue_type", "issue_description",
    "location_lat", "location_lon", "destination_lat", "destination_lon",
)
PARSE_FAILURES = {
    NLPTimeout: (ProcessingFailure.PROVIDER_TIMEOUT, 503),
    NLPProviderUnavailable: (ProcessingFailure.PROVIDER_UNAVAILABLE, 503),
    NLPInvalidResult: (ProcessingFailure.INVALID_NLP_RESULT, 502),
    NLPConfigurationError: (ProcessingFailure.NLP_CONFIGURATION_ERROR, 503),
    ProcessingResultInvalid: (ProcessingFailure.VALIDATION_ERROR, 502),
}
PARSE_FAILURE_TYPES = tuple(PARSE_FAILURES)


async def load_request(db: AsyncSession, request_id: uuid.UUID, *, lock: bool = False) -> ServiceRequest:
    stmt = select(ServiceRequest).where(ServiceRequest.id == request_id)
    if lock:
        stmt = stmt.with_for_update()
    request = await db.scalar(stmt)
    if request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Заявка с id={request_id} не найдена",
        )
    return request


async def check_customer(db: AsyncSession, customer_id: uuid.UUID | None) -> None:
    if customer_id is not None and await db.get(Customer, customer_id) is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="customer_not_found")


async def flush_request(db: AsyncSession, request: ServiceRequest) -> ServiceRequest:
    try:
        await db.flush()
    except IntegrityError as exc:
        driver_error = exc.orig.__cause__
        constraint = getattr(driver_error, "constraint_name", None)
        sqlstate = getattr(exc.orig, "sqlstate", None)
        if (sqlstate, constraint) == ("23505", "service_requests_external_id_key"):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="external_id_conflict") from exc
        if (sqlstate, constraint) == ("23503", "fk_service_requests_customer_id_customers"):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="customer_not_found") from exc
        raise
    await db.refresh(request)
    return request


@router.post(
    "",
    response_model=ServiceRequestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Создать новую сервисную заявку",
)
async def create_request(
    payload: ServiceRequestCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> Any:
    """Регистрирует обращение и исходное событие истории."""
    await check_customer(db, payload.customer_id)
    supplied = payload.model_dump(exclude_unset=True)
    if "external_id" in supplied:
        supplied["external_id"] = payload.external_id or None
    values = {
        **supplied,
        "source_channel": SourceChannel(payload.source_channel.value),
        "priority": Priority(payload.priority.value),
    }
    request_obj = ServiceRequest(**values, revision=1, field_sources=structured_sources({}, supplied, 1))
    db.add(request_obj)
    await record_status_transition(db, request_obj, RequestStatus.NEW, "request_created")
    return await flush_request(db, request_obj)


@router.get(
    "/stats/summary",
    summary="Сводная статистика по статусам и приоритетам заявок",
)
async def get_stats_summary(
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Получение агрегированных счетчиков заявок для дашборда/мониторинга."""
    status_counts_stmt = select(ServiceRequest.status, func.count(ServiceRequest.id)).group_by(
        ServiceRequest.status
    )
    priority_counts_stmt = select(ServiceRequest.priority, func.count(ServiceRequest.id)).group_by(
        ServiceRequest.priority
    )

    status_res = await db.execute(status_counts_stmt)
    priority_res = await db.execute(priority_counts_stmt)

    by_status = {s.value if hasattr(s, "value") else str(s): count for s, count in status_res.all()}
    by_priority = {p.value if hasattr(p, "value") else str(p): count for p, count in priority_res.all()}

    total_stmt = select(func.count(ServiceRequest.id))
    total = (await db.execute(total_stmt)).scalar() or 0

    return {
        "total_requests": total,
        "by_status": by_status,
        "by_priority": by_priority,
    }


@router.get(
    "",
    response_model=ServiceRequestListResponse,
    summary="Получить список заявок с фильтрацией и пагинацией",
)
async def list_requests(
    db: AsyncSession = Depends(get_db),
    status_filter: RequestStatusEnum | None = Query(None, alias="status"),
    priority_filter: PriorityEnum | None = Query(None, alias="priority"),
    source_channel: SourceChannelEnum | None = Query(None, alias="source_channel"),
    page: int = Query(1, ge=1, description="Номер страницы"),
    size: int = Query(20, ge=1, le=100, description="Количество элементов на странице"),
) -> Any:
    """Список заявок с возможностью фильтрации по статусу, приоритету и источнику."""
    query = select(ServiceRequest)
    count_query = select(func.count(ServiceRequest.id))

    if status_filter:
        query = query.where(ServiceRequest.status == RequestStatus(status_filter.value))
        count_query = count_query.where(ServiceRequest.status == RequestStatus(status_filter.value))

    if priority_filter:
        query = query.where(ServiceRequest.priority == Priority(priority_filter.value))
        count_query = count_query.where(ServiceRequest.priority == Priority(priority_filter.value))

    if source_channel:
        query = query.where(ServiceRequest.source_channel == SourceChannel(source_channel.value))
        count_query = count_query.where(ServiceRequest.source_channel == SourceChannel(source_channel.value))

    total = (await db.execute(count_query)).scalar() or 0

    query = (
        query.order_by(ServiceRequest.created_at.desc(), ServiceRequest.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    result = await db.execute(query)
    items = result.scalars().all()

    return {"items": list(items), "total": total, "page": page, "size": size}


@router.get(
    "/{request_id}",
    response_model=ServiceRequestResponse,
    summary="Получить детальную информацию по заявке",
)
async def get_request(
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Получение одной заявки по UUID."""
    return await load_request(db, request_id)


@router.patch(
    "/{request_id}",
    response_model=ServiceRequestResponse,
    summary="Частичное обновление полей заявки",
)
async def update_request(
    request_id: uuid.UUID,
    payload: ServiceRequestUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> Any:
    """Объединяет уточнение с текущей карточкой под блокировкой заявки."""
    req = await load_request(db, request_id, lock=True)
    if payload.expected_revision is not None and payload.expected_revision != req.revision:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="revision_conflict")
    if req.status not in EDITABLE_STATUSES or req.assigned_contractor_id is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="request_not_editable")

    proposed = payload.model_dump(exclude_unset=True)
    operator_notes = proposed.pop("operator_notes", req.operator_notes)
    try:
        changes, sources = prepare_input_changes(req, proposed)
    except ConfirmedInputConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="operator_confirmed_conflict") from exc
    sources_changed = sources != (req.field_sources or {})
    if not changes and not sources_changed and operator_notes == req.operator_notes:
        return req
    if changes or sources_changed:
        registration = {field: changes.get(field, getattr(req, field)) for field in REGISTRATION_FIELDS}
        if registration["service_type"] is None and "service_type" not in proposed:
            service_source = sources.get("service_type", {})
            if service_source.get("cleared") is not True:
                registration["service_type"] = service_source.get("original_value")
        try:
            ServiceRequestCreate(source_channel=req.source_channel.value, **registration)
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "code": "invalid_request_input",
                    "errors": exc.errors(include_url=False, include_context=False, include_input=False),
                },
            ) from exc
        if "customer_id" in changes:
            await check_customer(db, changes["customer_id"])

        for field, value in changes.items():
            setattr(req, field, Priority(value) if field == "priority" else value)
        req.revision += 1
        req.parsed_data = None
        req.ai_confidence_score = None
        clear_validation(req)
        await close_superseded_cases(db, req.id, req.revision, now=utcnow())
        await record_status_transition(db, req, RequestStatus.NEW, "input_updated")

    if sources_changed:
        req.field_sources = sources
    req.operator_notes = operator_notes
    return await flush_request(db, req)


@router.delete(
    "/{request_id}",
    response_model=ServiceRequestResponse,
    summary="Отмена (soft delete) заявки",
)
async def cancel_request(
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> Any:
    """Отменяет заявку до передачи в диспетчеризацию."""
    req = await load_request(db, request_id, lock=True)
    if req.status == RequestStatus.CANCELLED:
        return req
    if req.status not in CANCELLABLE_STATUSES or req.assigned_contractor_id is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="request_not_cancellable")
    clear_validation(req)
    await record_status_transition(db, req, RequestStatus.CANCELLED, "request_cancelled")
    return await flush_request(db, req)


@router.post(
    "/{request_id}/parse",
    response_model=ServiceRequestResponse,
    summary="Разобрать заявку и проверить готовность",
    responses={404: {"description": "Заявка отсутствует"}, 409: {"description": "Конфликт обработки"},
               502: {"description": "Некорректный результат обработки"}, 503: {"description": "Сервис недоступен"}},
)
async def parse_request_nlp(request_id: uuid.UUID) -> ServiceRequestResponse:
    timeout = settings.GIGACHAT_TIMEOUT_SECONDS
    # Keep a valid attempt deadline even if the adapter will reject its own configuration.
    nlp_timeout = timeout if settings.NLP_PROVIDER == "gigachat" and 0 < timeout <= 120 else 20
    processing = RequestProcessingService(database.async_session, nlp_timeout_seconds=nlp_timeout)
    try:
        attempt = await processing.start_attempt(request_id)
        try:
            result = await extract_request_nlp(attempt.raw_text, revision=attempt.key.revision, settings=settings)
            return await processing.finish_attempt(attempt.key, result)
        except PARSE_FAILURE_TYPES as exc:
            failure, http_code = next(policy for error, policy in PARSE_FAILURES.items() if isinstance(exc, error))
            paths = exc.paths if isinstance(exc, InvalidFieldSource) else ()
            await processing.fail_attempt(attempt.key, failure, paths=paths)
            raise HTTPException(status_code=http_code, detail=failure.value) from None
    except ProcessingRequestNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.code) from None
    except ProcessingAttemptConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.code.value) from None
    except ProcessingStorageUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=exc.code) from None


DISPATCH_ERROR_STATUS = {
    DispatchCode.NOT_FOUND: status.HTTP_404_NOT_FOUND,
    DispatchCode.NOT_READY: status.HTTP_409_CONFLICT,
    DispatchCode.ROUTE_GEOMETRY_REQUIRED: status.HTTP_409_CONFLICT,
    DispatchCode.ALREADY_STARTED: status.HTTP_409_CONFLICT,
    DispatchCode.CLARIFICATION_UNRESOLVED: status.HTTP_409_CONFLICT,
    DispatchCode.STORAGE_UNAVAILABLE: status.HTTP_503_SERVICE_UNAVAILABLE,
}


@router.post(
    "/{request_id}/assign",
    response_model=AssignmentResponse,
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Заявка отсутствует"},
        409: {
            "description": (
                "Заявка не готова (request_not_ready) или диспетчеризация уже начата "
                "(dispatch_already_started). Сохранённый результат доступен через "
                "GET /api/v1/requests/{request_id}/assignment. "
                "Эскалация уточнения ожидает решения оператора (clarification_escalation_unresolved). "
                "Для готовой карточки эвакуации без точек маршрута возвращаются "
                "route_geometry_required и пути полей."
            ),
        },
        503: {"description": "Хранилище временно недоступно"},
    },
    summary="Запустить подбор и назначение исполнителя по готовой заявке",
)
async def assign_contractor_endpoint(
    request_id: uuid.UUID,
    service: AssignmentService = Depends(get_assignment_service),
) -> AssignmentResponse:
    """Запускает подбор для готовой текущей ревизии и возвращает сохранённый результат.

    Для эвакуации МС3 использует сохранённые точки подачи и назначения.
    Повторный запуск уже начатой диспетчеризации возвращает 409.
    """
    try:
        assignment = await service.start_assignment(request_id)
    except DispatchError as exc:
        http_status = DISPATCH_ERROR_STATUS.get(exc.code, status.HTTP_409_CONFLICT)
        detail = {"code": exc.code.value, "paths": exc.paths} if exc.paths else exc.code.value
        raise HTTPException(status_code=http_status, detail=detail) from None
    return AssignmentResponse.model_validate(assignment)


@router.get(
    "/{request_id}/assignment",
    response_model=AssignmentResponse,
    responses={404: {"description": "Процесс подбора по заявке не найден"}},
    summary="Получить актуальный процесс подбора по заявке",
)
async def get_request_assignment_endpoint(
    request_id: uuid.UUID,
    service: AssignmentService = Depends(get_assignment_service),
) -> AssignmentResponse:
    assignment = await service.get_latest_assignment_for_request(request_id)
    if assignment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="assignment_not_found",
        )
    return AssignmentResponse.model_validate(assignment)
