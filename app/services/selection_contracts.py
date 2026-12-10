from __future__ import annotations

from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from schemas.selection_contracts import (
    AssignmentConfirmedEvent,
    EscalationEvent,
    EscalationResult,
    OfferDeliveryResult,
    OfferNotification,
    RankingRequest,
    RankingResponse,
)


class RankingServiceError(Exception):
    """Ошибка взаимодействия с модулем 3 (ранжирование)."""


class NotificationServiceError(Exception):
    """Ошибка взаимодействия с модулем 5 (офферы и эскалации)."""


class RankingClient(Protocol):
    """Интерфейс клиента модуля 3 для ранжирования топ-10 кандидатов."""

    async def rank_candidates(self, payload: RankingRequest) -> RankingResponse:
        ...


class Module5Client(Protocol):
    """Интерфейс клиента модуля 5 для отправки офферов и эскалаций."""

    async def send_offer(
        self, db: AsyncSession, offer: OfferNotification
    ) -> OfferDeliveryResult:
        ...

    async def notify_assigned(
        self, db: AsyncSession, event: AssignmentConfirmedEvent
    ) -> None:
        ...

    async def notify_escalation(
        self, db: AsyncSession, event: EscalationEvent
    ) -> EscalationResult:
        ...