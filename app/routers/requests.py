from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.request import Priority, RequestStatus, ServiceRequest, SourceChannel
from schemas.request import (
    ContractorAssignment,
    PriorityEnum,
    RequestStatusEnum,
    ServiceRequestCreate,
    ServiceRequestListResponse,
    ServiceRequestResponse,
    ServiceRequestUpdate,
    SourceChannelEnum,
)
from services.mock_dispatch import select_contractor
from services.mock_nlp import parse_request_text

router = APIRouter(prefix="/api/v1/requests", tags=["Заявки"])


@router.post(
    "",
    response_model=ServiceRequestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Создать новую сервисную заявку",
)
async def create_request(
    payload: ServiceRequestCreate,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Создание новой заявки с исходным текстом и контактами клиента."""
    request_obj = ServiceRequest(
        raw_text=payload.raw_text,
        client_name=payload.client_name,
        client_phone=payload.client_phone,
        source_channel=SourceChannel(payload.source_channel.value),
        priority=Priority(payload.priority.value),
        status=RequestStatus.NEW,
        vehicle_brand=payload.vehicle_brand,
        vehicle_model=payload.vehicle_model,
        vehicle_year=payload.vehicle_year,
        vehicle_license_plate=payload.vehicle_license_plate,
        issue_type=payload.issue_type,
        issue_description=payload.issue_description,
        location_lat=payload.location_lat,
        location_lon=payload.location_lon,
        location_address=payload.location_address,
        external_id=payload.external_id,
    )
    db.add(request_obj)
    await db.flush()
    await db.refresh(request_obj)
    return request_obj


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

    query = query.order_by(ServiceRequest.created_at.desc()).offset((page - 1) * size).limit(size)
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
    stmt = select(ServiceRequest).where(ServiceRequest.id == request_id)
    result = await db.execute(stmt)
    req = result.scalar_one_or_none()
    if not req:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Заявка с id={request_id} не найдена",
        )
    return req


@router.patch(
    "/{request_id}",
    response_model=ServiceRequestResponse,
    summary="Частичное обновление полей заявки",
)
async def update_request(
    request_id: uuid.UUID,
    payload: ServiceRequestUpdate,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Обновление атрибутов заявки (статус, контакты, машина, заметки оператора)."""
    stmt = select(ServiceRequest).where(ServiceRequest.id == request_id)
    result = await db.execute(stmt)
    req = result.scalar_one_or_none()
    if not req:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Заявка с id={request_id} не найдена",
        )

    update_data = payload.model_dump(exclude_unset=True)
    for field, val in update_data.items():
        if field == "status" and val is not None:
            req.status = RequestStatus(val)
        elif field == "priority" and val is not None:
            req.priority = Priority(val)
        else:
            setattr(req, field, val)

    await db.flush()
    await db.refresh(req)
    return req


@router.delete(
    "/{request_id}",
    response_model=ServiceRequestResponse,
    summary="Отмена (soft delete) заявки",
)
async def cancel_request(
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Мягкое удаление — перевод заявки в статус CANCELLED."""
    stmt = select(ServiceRequest).where(ServiceRequest.id == request_id)
    result = await db.execute(stmt)
    req = result.scalar_one_or_none()
    if not req:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Заявка с id={request_id} не найдена",
        )

    req.status = RequestStatus.CANCELLED
    await db.flush()
    await db.refresh(req)
    return req


@router.post(
    "/{request_id}/parse",
    response_model=ServiceRequestResponse,
    summary="Запуск mock NLP-парсинга текста заявки (симуляция GigaChat)",
)
async def parse_request_nlp(
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Извлечение структурированных сущностей из свободного текста обращения."""
    stmt = select(ServiceRequest).where(ServiceRequest.id == request_id)
    result = await db.execute(stmt)
    req = result.scalar_one_or_none()
    if not req:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Заявка с id={request_id} не найдена",
        )

    parsed_info, confidence = parse_request_text(req.raw_text)
    req.parsed_data = parsed_info.model_dump()
    req.ai_confidence_score = confidence
    req.status = RequestStatus.PARSED

    # Если в заявке не были заполнены поля, обогащаем их из parsed_data
    if not req.vehicle_brand and parsed_info.vehicle_brand:
        req.vehicle_brand = parsed_info.vehicle_brand
    if not req.vehicle_model and parsed_info.vehicle_model:
        req.vehicle_model = parsed_info.vehicle_model
    if not req.issue_type and parsed_info.issue_type:
        req.issue_type = parsed_info.issue_type
    if not req.issue_description and parsed_info.issue_details:
        req.issue_description = parsed_info.issue_details
    if not req.location_address and parsed_info.city:
        req.location_address = parsed_info.city

    await db.flush()
    await db.refresh(req)
    return req


@router.post(
    "/{request_id}/assign",
    response_model=ServiceRequestResponse,
    summary="Запуск подбора исполнителя (симуляция CatBoost/OR-Tools)",
)
async def assign_contractor_endpoint(
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Подбор подрядчика для выполнения заявки и назначение."""
    stmt = select(ServiceRequest).where(ServiceRequest.id == request_id)
    result = await db.execute(stmt)
    req = result.scalar_one_or_none()
    if not req:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Заявка с id={request_id} не найдена",
        )

    assignment: ContractorAssignment = select_contractor()
    req.assigned_contractor_id = assignment.contractor_id
    req.estimated_arrival_minutes = assignment.estimated_arrival_minutes
    req.status = RequestStatus.ASSIGNED

    if req.operator_notes:
        req.operator_notes += f"\nНазначен: {assignment.contractor_name} (Рейтинг: {assignment.rating}, Расстояние: {assignment.distance_km} км)"
    else:
        req.operator_notes = f"Назначен: {assignment.contractor_name} (Рейтинг: {assignment.rating}, Расстояние: {assignment.distance_km} км)"

    await db.flush()
    await db.refresh(req)
    return req
