from __future__ import annotations

import logging
import uuid

from schemas.selection_contracts import (
    AssignmentConfirmedEvent,
    EscalationEvent,
    EscalationResult,
    OfferDeliveryResult,
    OfferNotification,
)

logger = logging.getLogger(__name__)


class MockModule5Client:
    """Локальный мок модуля 5 (уведомления исполнителям и эскалация)."""

    def __init__(self) -> None:
        self.sent_offers: list[OfferNotification] = []
        self.confirmed_assignments: list[AssignmentConfirmedEvent] = []
        self.escalations: list[EscalationEvent] = []

    async def send_offer(self, db, offer: OfferNotification) -> OfferDeliveryResult:
        self.sent_offers.append(offer)
        message_id = f"mock-offer-{uuid.uuid4().hex[:10]}"
        logger.info(
            "Mock MS5: отправлен оффер assignment_id=%s attempt_order=%s contractor_id=%s",
            offer.assignment_id,
            offer.attempt_order,
            offer.contractor_id,
        )
        return OfferDeliveryResult(
            delivered=True,
            channel="mock",
            external_message_id=message_id,
        )

    async def notify_assigned(self, db, event: AssignmentConfirmedEvent) -> None:
        self.confirmed_assignments.append(event)
        logger.info(
            "Mock MS5: подтверждено назначение request_id=%s contractor_id=%s eta_min=%s",
            event.request_id,
            event.contractor_id,
            event.estimated_arrival_minutes,
        )

    async def notify_escalation(self, db, event: EscalationEvent) -> EscalationResult:
        self.escalations.append(event)
        escalation_id = f"mock-esc-{uuid.uuid4().hex[:10]}"
        logger.warning(
            "Mock MS5: эскалация request_id=%s reason=%s attempts=%s",
            event.request_id,
            event.reason.value,
            event.attempts_made,
        )
        return EscalationResult(accepted=True, escalation_id=escalation_id)