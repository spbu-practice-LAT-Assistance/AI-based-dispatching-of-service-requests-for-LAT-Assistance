"""Привязка Telegram-чатов исполнителей и запросы для contractor_bot (модуль 5).

Сервис тонкий над сессией БД: коммит делает роутер, ошибки бизнес-уровня
пробрасываются как ContractorBindingError с машинным кодом для HTTP-ответа.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncSession

from models.assignment import Assignment, AssignmentAttempt, AssignmentStatus, AttemptStatus
from models.contractor import Contractor
from models.request import ServiceRequest
from schemas.contractor_binding import ContractorAvailabilityResponse
from services.assignment_clarification import operator_snapshot


class ContractorBindingError(Exception):
    """Ошибка привязки: код используется как detail HTTP-ответа."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


async def sync_delivery_chats(db: AsyncSession, chat_id: int | None) -> None:
    """Назначаем адресата всем исполнителям, не затирая привязки по телефону."""
    target = chat_id if chat_id is not None else Contractor.bound_telegram_chat_id
    await db.execute(
        update(Contractor)
        .where(Contractor.telegram_chat_id.is_distinct_from(target))
        .values(telegram_chat_id=target)
    )


async def _fetch_by_chat(db: AsyncSession, telegram_chat_id: int) -> list[Contractor]:
    contractors = (
        await db.execute(
            select(Contractor).where(Contractor.telegram_chat_id == telegram_chat_id).order_by(Contractor.id)
        )
    ).scalars().all()
    if not contractors:
        raise ContractorBindingError("contractor_not_bound")
    return list(contractors)


def _profile(contractors: list[Contractor]) -> ContractorAvailabilityResponse:
    count = len(contractors)
    available = sum(c.is_available for c in contractors)
    return ContractorAvailabilityResponse(
        contractor_id=contractors[0].id if count == 1 else None,
        name=contractors[0].name if count == 1 else f"Исполнителей в чате: {count}",
        contractor_count=count,
        available_count=available,
        is_available=available > 0,
    )


async def bind_chat(
    db: AsyncSession,
    telegram_chat_id: int,
    contractor_id: str | None = None,
    phone: str | None = None,
) -> Contractor:
    """Привязывает чат к исполнителю по коду подрядчика или номеру телефона.

    Личная привязка чата уникальна. Общий адрес доставки задаётся при запуске.
    """
    if contractor_id is None and phone is None:
        raise ContractorBindingError("contractor_identifier_required")
    query = select(Contractor)
    if contractor_id is not None:
        query = query.where(Contractor.id == contractor_id)
    else:
        # Telegram передаёт цифры, в справочнике встречаются "+7 (812) ...".
        digits = "".join(c for c in phone if c.isdigit())
        if not digits:
            raise ContractorBindingError("contractor_identifier_required")
        query = query.where(func.regexp_replace(Contractor.contact_phone, "[^0-9]", "", "g") == digits)
    try:
        contractor = (await db.execute(query.with_for_update())).scalar_one_or_none()
    except MultipleResultsFound:
        raise ContractorBindingError("ambiguous_phone") from None
    if contractor is None:
        raise ContractorBindingError("contractor_not_found")
    if contractor.telegram_chat_id == telegram_chat_id:
        return contractor
    if contractor.telegram_chat_id is not None or contractor.bound_telegram_chat_id not in (None, telegram_chat_id):
        raise ContractorBindingError("contractor_already_bound")

    owner = (
        await db.execute(
            select(Contractor).where(Contractor.bound_telegram_chat_id == telegram_chat_id)
        )
    ).scalar_one_or_none()
    if owner is not None and owner.id != contractor.id:
        raise ContractorBindingError("chat_already_bound")

    contractor.bound_telegram_chat_id = contractor.telegram_chat_id = telegram_chat_id
    return contractor


async def set_availability(
    db: AsyncSession, telegram_chat_id: int, is_available: bool
) -> ContractorAvailabilityResponse:
    """Переключает смену для исполнителей, обслуживаемых этим чатом."""
    contractors = await _fetch_by_chat(db, telegram_chat_id)
    for contractor in contractors:
        contractor.is_available = is_available
    return _profile(contractors)


def _offer_dict(attempt: AssignmentAttempt) -> dict[str, Any]:
    return {
        "assignment_id": str(attempt.assignment_id),
        "attempt_id": str(attempt.id),
        "attempt_order": attempt.attempt_order,
        "eta_to_pickup_seconds": attempt.eta_to_pickup_seconds,
        "estimated_price": float(attempt.estimated_price) if attempt.estimated_price is not None else None,
        "expires_at": attempt.expires_at,
    }


def _active_dict(assignment: Assignment) -> dict[str, Any]:
    return {
        "assignment_id": str(assignment.id),
        "request_id": str(assignment.request_id),
        "assigned_price": float(assignment.assigned_price) if assignment.assigned_price is not None else None,
    }


async def fetch_active(db: AsyncSession, telegram_chat_id: int, now) -> dict[str, Any]:
    """Активные офферы и принятые назначения исполнителя.

    Используется contractor_bot для восстановления состояния после перезапуска.
    """
    contractors = await _fetch_by_chat(db, telegram_chat_id)
    names = {c.id: c.name for c in contractors}

    offers = (
        await db.execute(
            select(AssignmentAttempt, ServiceRequest)
            .join(Assignment, AssignmentAttempt.assignment_id == Assignment.id)
            .join(ServiceRequest, ServiceRequest.id == Assignment.request_id)
            .where(
                AssignmentAttempt.contractor_id.in_(names.keys()),
                AssignmentAttempt.status == AttemptStatus.OFFERED,
                Assignment.status == AssignmentStatus.SEARCHING,
                Assignment.window_expires_at > now,
                AssignmentAttempt.expires_at > now,
            )
            .order_by(AssignmentAttempt.offered_at)
        )
    ).all()

    active = (
        await db.execute(
            select(Assignment, ServiceRequest).join(ServiceRequest, ServiceRequest.id == Assignment.request_id).where(
                Assignment.assigned_contractor_id.in_(names.keys()),
                Assignment.status == AssignmentStatus.ASSIGNED,
            )
        )
    ).all()

    async def route(request: ServiceRequest, contractor_id: str) -> dict[str, str]:
        # Та же версия маршрута, что была отправлена в уведомлении МС5.
        snapshot = await operator_snapshot(db, request)
        return {
            "contractor_id": contractor_id,
            "contractor_name": names[contractor_id],
            "request_id": str(request.id),
            "city": snapshot.city,
            "location_address": snapshot.location_address,
            "destination_address": snapshot.destination_address,
            "vehicle_category": snapshot.vehicle_category,
        }

    return {
        **_profile(contractors).model_dump(),
        "offers": [
            _offer_dict(attempt) | await route(request, attempt.contractor_id) for attempt, request in offers
        ],
        "active_assignments": [
            _active_dict(assignment) | await route(request, assignment.assigned_contractor_id)
            for assignment, request in active
        ],
    }
