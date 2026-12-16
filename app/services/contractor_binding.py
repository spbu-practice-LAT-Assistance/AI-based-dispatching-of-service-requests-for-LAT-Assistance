"""Привязка Telegram-чатов исполнителей и запросы для contractor_bot (модуль 5).

Сервис тонкий над сессией БД: коммит делает роутер, ошибки бизнес-уровня
пробрасываются как ContractorBindingError с машинным кодом для HTTP-ответа.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.assignment import Assignment, AssignmentAttempt, AssignmentStatus, AttemptStatus
from models.contractor import Contractor


class ContractorBindingError(Exception):
    """Ошибка привязки: код используется как detail HTTP-ответа."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


async def _fetch_by_chat(db: AsyncSession, telegram_chat_id: int) -> Contractor:
    contractor = (
        await db.execute(
            select(Contractor).where(Contractor.telegram_chat_id == telegram_chat_id)
        )
    ).scalar_one_or_none()
    if contractor is None:
        raise ContractorBindingError("contractor_not_bound")
    return contractor


async def bind_chat(
    db: AsyncSession,
    telegram_chat_id: int,
    contractor_id: str | None = None,
    phone: str | None = None,
) -> Contractor:
    """Привязывает чат к исполнителю по коду подрядчика или номеру телефона.

    Один чат может быть привязан только к одному исполнителю.
    """
    if contractor_id is None and phone is None:
        raise ContractorBindingError("contractor_identifier_required")
    query = select(Contractor)
    if contractor_id is not None:
        query = query.where(Contractor.id == contractor_id)
    else:
        query = query.where(Contractor.contact_phone == phone)
    contractor = (await db.execute(query)).scalar_one_or_none()
    if contractor is None:
        raise ContractorBindingError("contractor_not_found")

    owner = (
        await db.execute(
            select(Contractor).where(Contractor.telegram_chat_id == telegram_chat_id)
        )
    ).scalar_one_or_none()
    if owner is not None and owner.id != contractor.id:
        raise ContractorBindingError("chat_already_bound")

    contractor.telegram_chat_id = telegram_chat_id
    return contractor


async def set_availability(
    db: AsyncSession, telegram_chat_id: int, is_available: bool
) -> Contractor:
    """Переключает статус смены исполнителя по привязанному чату."""
    contractor = await _fetch_by_chat(db, telegram_chat_id)
    contractor.is_available = is_available
    return contractor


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
    contractor = await _fetch_by_chat(db, telegram_chat_id)

    offers = (
        await db.execute(
            select(AssignmentAttempt)
            .join(Assignment, AssignmentAttempt.assignment_id == Assignment.id)
            .where(
                AssignmentAttempt.contractor_id == contractor.id,
                AssignmentAttempt.status == AttemptStatus.OFFERED,
                Assignment.status == AssignmentStatus.SEARCHING,
                AssignmentAttempt.expires_at > now,
            )
            .order_by(AssignmentAttempt.offered_at)
        )
    ).scalars().all()

    active = (
        await db.execute(
            select(Assignment).where(
                Assignment.assigned_contractor_id == contractor.id,
                Assignment.status == AssignmentStatus.ASSIGNED,
            )
        )
    ).scalars().all()

    return {
        "contractor_id": contractor.id,
        "name": contractor.name,
        "offers": [_offer_dict(attempt) for attempt in offers],
        "active_assignments": [_active_dict(assignment) for assignment in active],
    }
