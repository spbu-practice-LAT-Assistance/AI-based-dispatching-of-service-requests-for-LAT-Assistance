"""Реализация клиента модуля 5 по контракту Module5Client (модуль 2).

Методы протокола принимают активную сессию БД (db) первым аргументом:
клиент работает внутри транзакции модуля 2 и не делает commit().
Коммит остаётся на стороне модуля 2 — при сбое модуля 5 вся
транзакция подбора откатывается, рассинхрон статусов невозможен.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from models.sla_case import SlaStage, SlaViolationReason
from schemas.routing import RouteStatus
from schemas.selection_contracts import (
    AssignmentConfirmedEvent,
    EscalationEvent,
    EscalationReason,
    EscalationResult,
    OfferDeliveryResult,
    OfferNotification,
)
from services import sla as sla_service
from services.selection_contracts import NotificationServiceError, NotificationStage, failure_category
from services.worker_items import is_local_database_failure

logger = logging.getLogger(__name__)

# Маппинг причин эскалации модуля 2 на хранимые причины SlaCase.
# Оригинальное значение дополнительно сохраняется в details["source_reason"].
REASON_MAP: dict[EscalationReason, SlaViolationReason] = {
    EscalationReason.NO_CANDIDATES: SlaViolationReason.NO_ELIGIBLE_CONTRACTORS,
    EscalationReason.ALL_CANDIDATES_EXHAUSTED: SlaViolationReason.CANDIDATES_EXHAUSTED,
    EscalationReason.WINDOW_TIMEOUT: SlaViolationReason.SLA_WINDOW_EXPIRED,
    EscalationReason.RANKING_UNAVAILABLE: SlaViolationReason.PROVIDER_ERROR,
}


class Module5ClientImpl:
    """Клиент модуля 5 для модуля 2: офферы, подтверждения, эскалации.

    Работает в переданной транзакции модуля 2: собственной сессии
    и commit() у методов нет, исключения пробрасываются наружу,
    чтобы модуль 2 откатил всю транзакцию подбора.
    """

    async def send_offer(self, db: AsyncSession, offer: OfferNotification) -> OfferDeliveryResult:
        """Доставляет оффер исполнителю.

        Реального канала доставки в MVP нет: оффер фиксируется в журнале,
        ответ помечает доставку как успешную через канал "log".
        Ориентировочная стоимость заказа включается в полезную нагрузку,
        только если модуль 2 её передал (estimated_price is None — строка опускается).
        """
        message_id = f"sla-offer-{uuid.uuid4().hex[:10]}"
        price_note = (
            f" estimated_price={offer.estimated_price:.2f}₽"
            if offer.estimated_price is not None
            else ""
        )
        logger.info(
            "МС5: подготовлен оффер persistence=pending_commit request_id=%s "
            "assignment_id=%s attempt_order=%s contractor_id=%s expires_at=%s%s",
            offer.request_id,
            offer.assignment_id,
            offer.attempt_order,
            offer.contractor_id,
            offer.expires_at,
            price_note,
        )
        return OfferDeliveryResult(
            delivered=True,
            channel="log",
            external_message_id=message_id,
        )

    async def notify_assigned(self, db: AsyncSession, event: AssignmentConfirmedEvent) -> None:
        """Запускает SLA-контроль исполнения: дедлайн = assigned_at + ETA прибытия.

        Без ETA контроль не открывается: контролировать нечего.
        Согласованная стоимость заказа (estimated_price) сохраняется
        в деталях открываемого случая вместе с идентификатором назначения.
        """
        if event.estimated_arrival_minutes is None:
            logger.info(
                "МС5: назначение request_id=%s без ETA, контроль исполнения не открыт",
                event.request_id,
            )
            return
        deadline = event.assigned_at + timedelta(minutes=event.estimated_arrival_minutes)
        details = (
            {"estimated_price": event.estimated_price}
            if event.estimated_price is not None
            else None
        )
        try:
            if details is not None:
                await sla_service.start_control(
                    db, event.request_id, SlaStage.EXECUTION, deadline,
                    details=details, assignment_id=event.assignment_id,
                )
            else:
                await sla_service.start_control(
                    db, event.request_id, SlaStage.EXECUTION, deadline,
                    assignment_id=event.assignment_id,
                )
        except Exception as exc:
            category = failure_category(exc)
            local_database_failure = isinstance(exc, DBAPIError) and is_local_database_failure(exc)
        else:
            self._log_prepared_control(event, deadline)
            return
        raise NotificationServiceError(
            NotificationStage.NOTIFY_ASSIGNED, category=category, local_database_failure=local_database_failure,
            request_id=event.request_id, assignment_id=event.assignment_id,
        ) from None

    @staticmethod
    def _log_prepared_control(event: AssignmentConfirmedEvent, deadline: datetime) -> None:
        price_note = (
            f" estimated_price={event.estimated_price:.2f}₽"
            if event.estimated_price is not None
            else ""
        )
        logger.info(
            "МС5: подготовлен контроль исполнения persistence=pending_commit "
            "request_id=%s assignment_id=%s deadline=%s%s",
            event.request_id,
            event.assignment_id,
            deadline,
            price_note,
        )

    async def notify_escalation(self, db: AsyncSession, event: EscalationEvent) -> EscalationResult:
        """Регистрирует эскалацию и возвращает подтверждение с идентификатором случая."""
        reason = REASON_MAP[event.reason]
        diagnostics = event.details.get("ranking_diagnostics")
        if event.reason is EscalationReason.NO_CANDIDATES and isinstance(diagnostics, dict):
            if diagnostics.get("missing_request_geometry"):
                reason = SlaViolationReason.NEEDS_CLARIFICATION
            elif diagnostics.get("route_status") == RouteStatus.NO_ROUTE:
                reason = SlaViolationReason.NO_ROUTE
        details = {
            "assignment_id": str(event.assignment_id),
            "request_revision": event.request_revision,
            "attempts_made": event.attempts_made,
            "source_reason": event.reason.value,
            **event.details,
        }
        try:
            case = await sla_service.register_escalation(
                db,
                request_id=event.request_id,
                stage=SlaStage.ASSIGNMENT,
                deadline=event.escalated_at,
                reason=reason,
                details=details,
                now=event.escalated_at,
            )
        except Exception as exc:
            category = failure_category(exc)
            local_database_failure = isinstance(exc, DBAPIError) and is_local_database_failure(exc)
        else:
            logger.warning(
                "МС5: подготовлена эскалация persistence=pending_commit "
                "request_id=%s revision=%s reason=%s case_id=%s",
                event.request_id, event.request_revision, event.reason.value, case.id,
            )
            return EscalationResult(accepted=True, escalation_id=str(case.id))
        raise NotificationServiceError(
            NotificationStage.NOTIFY_ESCALATION, category=category, local_database_failure=local_database_failure,
            request_id=event.request_id, assignment_id=event.assignment_id,
            revision=event.request_revision,
        ) from None
