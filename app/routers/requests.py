from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import Customer
from models.request import Priority, RequestStatus, ServiceRequest, SourceChannel
from schemas.request import (
    PriorityEnum,
    RequestStatusEnum,
    ServiceRequestCreate,
    ServiceRequestListResponse,
    ServiceRequestResponse,
    ServiceRequestUpdate,
    SourceChannelEnum,
)
from services.mock_nlp import parse_request_text
from services.request_history import record_status_transition
from services.request_intake import (
    ConfirmedInputConflict, clear_validation, enrich_from_mock, prepare_input_changes, structured_sources,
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

    return ServiceRequestListResponse(
        items=list(items),
        total=total,
        page=page,
        size=size,
    )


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

    proposed = payload.model_dump(exclude_unset=True)
    operator_notes = proposed.pop("operator_notes", req.operator_notes)
    try:
        changes, sources = prepare_input_changes(req, proposed)
    except ConfirmedInputConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="operator_confirmed_conflict") from exc
    sources_changed = sources != (req.field_sources or {})
    if not changes and not sources_changed and operator_notes == req.operator_notes:
        return req
    if req.status not in EDITABLE_STATUSES or req.assigned_contractor_id is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="request_not_editable")

    if changes or sources_changed:
        registration = {field: changes.get(field, getattr(req, field)) for field in REGISTRATION_FIELDS}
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
    summary="Запуск mock NLP-парсинга текста заявки (симуляция GigaChat)",
)
async def parse_request_nlp(
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> Any:
    """Извлечение структурированных сущностей из свободного текста обращения."""
    req = await load_request(db, request_id, lock=True)
    if req.status not in EDITABLE_STATUSES or req.assigned_contractor_id is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="request_not_parseable")
    if not req.raw_text or not req.raw_text.strip():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="request_text_required",
        )

    parsed_info, confidence = parse_request_text(req.raw_text)
    clear_validation(req)
    req.parsed_data = parsed_info.model_dump()
    req.ai_confidence_score = confidence
    enrich_from_mock(req, parsed_info)
    await record_status_transition(db, req, RequestStatus.PARSED, "mock_parse_completed")
    return await flush_request(db, req)


@router.post(
    "/{request_id}/assign",
    response_model=ServiceRequestResponse,
    summary="Проверка доступности назначения",
)
async def assign_contractor_endpoint(
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Блокирует назначение до появления проверки готовности."""
    await load_request(db, request_id)
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="request_not_ready")
