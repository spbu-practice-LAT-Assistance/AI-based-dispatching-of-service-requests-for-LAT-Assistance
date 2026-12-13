from __future__ import annotations

from enum import StrEnum
from typing import Protocol
from uuid import UUID

from sqlalchemy.exc import DBAPIError, TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from schemas.contractor_rating import RankingDiagnostics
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

    def __init__(self, message: str, *, diagnostics: RankingDiagnostics | None = None) -> None:
        self.diagnostics = diagnostics
        super().__init__(message)


class NotificationStage(StrEnum):
    CONFIGURATION = "configuration"
    SEND_OFFER = "send_offer"
    NOTIFY_ASSIGNED = "notify_assigned"
    NOTIFY_ESCALATION = "notify_escalation"

    @property
    def failure_code(self) -> str:
        return f"module5_{self.value}_failed"


class FailureCategory(StrEnum):
    DATABASE = "database"
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    UNEXPECTED = "unexpected"


def failure_category(exc: Exception) -> FailureCategory:
    if isinstance(exc, NotificationServiceError):
        return exc.category
    if isinstance(exc, DBAPIError):
        return FailureCategory.DATABASE
    if isinstance(exc, (TimeoutError, SQLAlchemyTimeoutError)):
        return FailureCategory.TIMEOUT
    if isinstance(exc, ConnectionError):
        return FailureCategory.CONNECTION
    return FailureCategory.UNEXPECTED


class NotificationServiceError(Exception):
    """Безопасная диагностика ошибки МС5 на границах приложения."""

    def __init__(
        self,
        stage: NotificationStage,
        *,
        category: FailureCategory = FailureCategory.UNEXPECTED,
        request_id: UUID | None = None,
        assignment_id: UUID | None = None,
        revision: int | None = None,
        local_database_failure: bool = False,
    ) -> None:
        self.stage = NotificationStage(stage)
        self.category = FailureCategory(category)
        self.request_id = request_id if isinstance(request_id, UUID) else None
        self.assignment_id = assignment_id if isinstance(assignment_id, UUID) else None
        self.revision = revision if type(revision) is int else None
        self.local_database_failure = self.category is FailureCategory.DATABASE and local_database_failure
        self.code = self.stage.failure_code
        super().__init__(self.code)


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