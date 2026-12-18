"""Ручки для contractor_bot: привязка чата, смена, активные назначения (модуль 5)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from schemas.contractor_binding import (
    ContractorAvailabilityRequest,
    ContractorAvailabilityResponse,
    ContractorBindRequest,
    ContractorBindResponse,
)
from services import contractor_binding as binding_service
from services import sla as sla_service

router = APIRouter(prefix="/api/v1/contractors", tags=["Исполнители (Telegram)"])


@router.post(
    "/bind",
    response_model=ContractorBindResponse,
    summary="Привязать Telegram-чат исполнителя",
    responses={
        404: {"description": "Исполнитель не найден"},
        409: {"description": "Чат или исполнитель уже привязан, либо номер неоднозначен"},
        422: {"description": "Не передан ни код подрядчика, ни телефон"},
    },
)
async def bind_contractor(
    payload: ContractorBindRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> ContractorBindResponse:
    try:
        contractor = await binding_service.bind_chat(
            db,
            payload.telegram_chat_id,
            contractor_id=payload.contractor_id,
            phone=payload.phone,
        )
    except binding_service.ContractorBindingError as exc:
        code = {
            "contractor_not_found": status.HTTP_404_NOT_FOUND,
            "contractor_identifier_required": status.HTTP_422_UNPROCESSABLE_CONTENT,
        }.get(exc.code, status.HTTP_409_CONFLICT)
        raise HTTPException(status_code=code, detail=exc.code) from None
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        # Два параллельных /bind для разных исполнителей из одного чата.
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        raise HTTPException(status_code=409, detail="chat_already_bound") from None
    return ContractorBindResponse(
        contractor_id=contractor.id,
        name=contractor.name,
        telegram_chat_id=payload.telegram_chat_id,
    )


@router.post(
    "/availability",
    response_model=ContractorAvailabilityResponse,
    summary="Переключить статус смены исполнителя",
    responses={404: {"description": "Чат не привязан ни к одному исполнителю"}},
)
async def set_availability(
    payload: ContractorAvailabilityRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> ContractorAvailabilityResponse:
    try:
        profile = await binding_service.set_availability(
            db, payload.telegram_chat_id, payload.is_available
        )
    except binding_service.ContractorBindingError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=exc.code
        ) from None
    await db.commit()
    return profile


@router.get(
    "/me/active",
    summary="Активные офферы и назначения исполнителя по привязанному чату",
    responses={404: {"description": "Чат не привязан ни к одному исполнителю"}},
)
async def get_active(
    telegram_chat_id: int = Query(description="ID привязанного Telegram-чата"),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict:
    try:
        return await binding_service.fetch_active(
            db, telegram_chat_id, now=sla_service.utcnow()
        )
    except binding_service.ContractorBindingError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=exc.code
        ) from None
