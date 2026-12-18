"""Реализация клиента модуля 5 по контракту Module5Client (модуль 2).

Методы протокола принимают активную сессию БД (db) первым аргументом:
клиент работает внутри транзакции модуля 2 и не делает commit().
Коммит остаётся на стороне модуля 2 — при сбое модуля 5 вся
транзакция подбора откатывается, рассинхрон статусов невозможен.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.contractor import Contractor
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
from services import telegram_notify
from services.selection_contracts import NotificationServiceError

logger = logging.getLogger(__name__)


async def _resolve_contractor_chat(db: AsyncSession, contractor_id: str) -> int | None:
    """Привязанный Telegram-чат подрядчика; None при сбое запроса."""
    try:
        result = await db.execute(
            select(Contractor.telegram_chat_id).where(Contractor.id == contractor_id)
        )
        return result.scalar_one_or_none()
    except Exception:
        logger.exception(
            "МС5: не удалось получить telegram_chat_id подрядчика %s", contractor_id
        )
        return None


async def push_operator_case(db: AsyncSession, case) -> None:
    """Пуш SLA-случая операторам в Telegram (фоном, не ломает основной поток).

    Ничего не делает, если токен операторского бота не задан или список
    операторских чатов пуст: уведомление уже есть в log. Сводка по заявке
    и контакты исполнителя подтягиваются из БД; при сбое запроса пуш
    уходит с базовым текстом.
    """
    token = settings.TELEGRAM_OPERATOR_BOT_TOKEN
    chat_ids = settings.TELEGRAM_OPERATOR_CHAT_IDS
    if token is None or not chat_ids:
        return
    details = case.details or {}
    reason = (
        case.violation_reason.value
        if case.violation_reason is not None
        else "unknown"
    )
    try:
        context = await collect_request_context(db, case)
    except Exception:
        logger.exception(
            "МС5: не удалось собрать контекст заявки для пуша оператору case_id=%s",
            case.id,
        )
        context = {}
    text = telegram_notify.format_operator_message(
        case_id=str(case.id),
        request_id=str(case.request_id),
        stage=case.stage.value,
        reason=reason,
        deadline=case.deadline,
        attempts_made=details.get("attempts_made"),
        source_reason=details.get("source_reason"),
        missing_fields=details.get("missing_fields"),
        comment=details.get("comment"),
        context=context,
    )
    telegram_notify.schedule_operator_messages(
        token.get_secret_value(),
        chat_ids,
        text,
        reply_markup=telegram_notify.operator_keyboard(
            str(case.id),
            str(case.request_id),
            answer_required=details.get("source_reason") == "operator_clarification",
        ),
        timeout=settings.TELEGRAM_NOTIFICATION_TIMEOUT_SECONDS,
    )


async def collect_request_context(db: AsyncSession, case) -> dict:
    """Сводка по заявке и контакты исполнителя для операторского пуша.

    Для просрочки исполнения дополнительно подтягивает назначение
    и контакты исполнителя, чтобы оператор мог связаться напрямую.
    """
    from models.assignment import Assignment
    from models.request import ServiceRequest

    context: dict = {}
    request = await db.get(ServiceRequest, case.request_id)
    if request is not None:
        context["status"] = request.status.value
        context["city"] = request.city
        context["location_address"] = request.location_address
        context["destination_address"] = request.destination_address
        vehicle = " ".join(
            part
            for part in (
                request.vehicle_brand,
                request.vehicle_model,
                request.vehicle_category,
            )
            if part
        )
        context["vehicle"] = vehicle or None
        context["client_name"] = request.client_name
        context["client_phone"] = request.client_phone
        context["raw_text"] = request.raw_text
    if case.violation_reason == SlaViolationReason.EXECUTION_OVERDUE:
        assignment = (
            await db.scalars(
                select(Assignment)
                .where(Assignment.request_id == case.request_id)
                .order_by(Assignment.request_revision.desc())
                .limit(1)
            )
        ).first()
        if assignment is not None and assignment.assigned_contractor_id:
            contractor = await db.get(Contractor, assignment.assigned_contractor_id)
            if contractor is not None:
                context["contractor_name"] = contractor.name
                context["contractor_phone"] = contractor.contact_phone
            if assignment.assigned_price is not None:
                context["assigned_price"] = float(assignment.assigned_price)
    return context

# Маппинг причин эскалации модуля 2 на хранимые причины SlaCase.
# Оригинальное значение дополнительно сохраняется в details["source_reason"].
REASON_MAP: dict[EscalationReason, SlaViolationReason] = {
    EscalationReason.NO_ROUTE: SlaViolationReason.NO_ROUTE,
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

        Основной канал — Telegram: если задан токен и у подрядчика привязан
        telegram_chat_id, карточка оффера с кнопками уходит фоновой задачей
        и не блокирует транзакцию подбора. Иначе оффер фиксируется в журнале
        (канал "log"), как раньше. Ориентировочная стоимость включается
        только если модуль 2 её передал.
        """
        message_id = f"sla-offer-{uuid.uuid4().hex[:10]}"
        secret = settings.TELEGRAM_CONTRACTOR_BOT_TOKEN
        token = secret.get_secret_value().strip() if secret is not None else ""
        if token:
            chat_id = await _resolve_contractor_chat(db, offer.contractor_id)
            if chat_id is not None:
                telegram_notify.schedule_offer(
                    token,
                    chat_id,
                    offer,
                    settings.TELEGRAM_NOTIFICATION_TIMEOUT_SECONDS,
                )
                logger.info(
                    "МС5: оффер assignment_id=%s contractor_id=%s запланирован "
                    "в Telegram (chat_id=%s)",
                    offer.assignment_id,
                    offer.contractor_id,
                    chat_id,
                )
                return OfferDeliveryResult(
                    delivered=True,
                    channel="telegram",
                    external_message_id=message_id,
                )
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

    async def notify_assigned(self, db: AsyncSession, event: AssignmentConfirmedEvent) -> None:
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
            if details is not None:
                await sla_service.start_control(
                    db, event.request_id, SlaStage.EXECUTION, deadline,
                    details=details,
                )
            else:
                await sla_service.start_control(
                    db, event.request_id, SlaStage.EXECUTION, deadline,
                )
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

    async def notify_escalation(self, db: AsyncSession, event: EscalationEvent) -> EscalationResult:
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
        await push_operator_case(db, case)
        return EscalationResult(accepted=True, escalation_id=str(case.id))
