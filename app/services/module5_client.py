"""Реализация клиента модуля 5 по контракту Module5Client (модуль 2).

Методы протокола не принимают сессию БД, поэтому реализация
открывает собственную сессию через фабрику async_session.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta, timezone

from sqlalchemy.ext.asyncio import async_sessionmaker

from database import async_session
from models.sla_case import SlaStage, SlaViolationReason
from schemas.selection_contracts import (
    AssignmentConfirmedEvent,
    EscalationEvent,
    EscalationReason,
    EscalationResult,
    OfferDeliveryResult,
    OfferNotification,
)
from services import sla as sla_service
from services.selection_contracts import NotificationServiceError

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
    """Клиент модуля 5 для модуля 2: офферы, подтверждения, эскалации."""

    def __init__(self, session_factory: async_sessionmaker = async_session) -> None:
        self._sessions = session_factory

    async def send_offer(self, offer: OfferNotification) -> OfferDeliveryResult:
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
            "МС5: оффер assignment_id=%s attempt_order=%s contractor_id=%s expires_at=%s%s",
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

    async def notify_assigned(self, event: AssignmentConfirmedEvent) -> None:
        """Запускает SLA-контроль исполнения: дедлайн = assigned_at + ETA прибытия.

        Без ETA контроль не открывается: контролировать нечего.
        Согласованная стоимость заказа (estimated_price) сохраняется
        в деталях открываемого случая для контекста SLA-мониторинга;
        если модуль 2 её не передал, details не заполняются.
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
            async with self._sessions() as db:
                if details is not None:
                    await sla_service.start_control(
                        db, event.request_id, SlaStage.EXECUTION, deadline,
                        details=details,
                    )
                else:
                    await sla_service.start_control(
                        db, event.request_id, SlaStage.EXECUTION, deadline,
                    )
                await db.commit()
        except Exception as exc:
            raise NotificationServiceError(
                f"МС5: не удалось открыть контроль исполнения "
                f"request_id={event.request_id}: {exc}"
            ) from exc
        price_note = (
            f" estimated_price={event.estimated_price:.2f}₽"
            if event.estimated_price is not None
            else ""
        )
        logger.info(
            "МС5: открыт контроль исполнения request_id=%s deadline=%s%s",
            event.request_id,
            deadline,
            price_note,
        )

    async def notify_escalation(self, event: EscalationEvent) -> EscalationResult:
        """Регистрирует эскалацию и возвращает подтверждение с идентификатором случая."""
        reason = REASON_MAP[event.reason]
        details = {
            "assignment_id": str(event.assignment_id),
            "request_revision": event.request_revision,
            "attempts_made": event.attempts_made,
            "source_reason": event.reason.value,
            **event.details,
        }
        try:
            async with self._sessions() as db:
                case = await sla_service.register_escalation(
                    db,
                    request_id=event.request_id,
                    stage=SlaStage.ASSIGNMENT,
                    deadline=event.escalated_at,
                    reason=reason,
                    details=details,
                    now=event.escalated_at,
                )
                await db.commit()
        except Exception as exc:
            raise NotificationServiceError(
                f"МС5: не удалось зарегистрировать эскалацию "
                f"request_id={event.request_id}: {exc}"
            ) from exc
        logger.warning(
            "МС5: эскалация request_id=%s reason=%s case_id=%s",
            event.request_id,
            event.reason.value,
            case.id,
        )
        return EscalationResult(accepted=True, escalation_id=str(case.id))
