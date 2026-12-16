"""Доставка уведомлений исполнителям через Telegram (модуль 5).

Бэкенд — единственный отправитель уведомлений. Если токен не задан
или у исполнителя нет привязанного chat_id, уведомление остаётся в log.
Отправка выполняется фоновой задачей и не блокирует каскад подбора:
сбой Telegram API не откатывает транзакцию модуля 2.

Формат callback_data кнопок оффера ("acc:" / "rej:") зафиксирован
совместно с contractor_bot (модуль 2) и является контрактом интерфейса.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from schemas.selection_contracts import OfferNotification

logger = logging.getLogger(__name__)

API_URL_TEMPLATE = "https://api.telegram.org/bot{token}/sendMessage"

ACCEPT_PREFIX = "acc"
REJECT_PREFIX = "rej"


def callback_data(prefix: str, offer: OfferNotification) -> str:
    """Callback-строка кнопки оффера; формат зафиксирован с contractor_bot."""
    return f"{prefix}:{offer.assignment_id}:{offer.attempt_id}"


def offer_keyboard(offer: OfferNotification) -> dict[str, Any]:
    """Inline-клавиатура оффера: принять / отклонить."""
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Принять", "callback_data": callback_data(ACCEPT_PREFIX, offer)},
                {"text": "❌ Отклонить", "callback_data": callback_data(REJECT_PREFIX, offer)},
            ]
        ]
    }


def format_offer_message(offer: OfferNotification) -> str:
    """Текст карточки оффера для исполнителя.

    Стоимость включается только если модуль 2 её передал;
    estimated_price=None не приводит к падению форматирования.
    """
    eta_minutes = (
        f"~{max(1, round(offer.eta_to_pickup_seconds / 60))} мин"
        if offer.eta_to_pickup_seconds is not None
        else "уточняется"
    )
    price_line = (
        f"💰 Ориентировочная стоимость: {offer.estimated_price:.0f} ₽\n"
        if offer.estimated_price is not None
        else ""
    )
    return (
        "🚛 Новый заказ\n"
        f"Город: {offer.city}\n"
        f"Откуда: {offer.location_address}\n"
        f"Куда: {offer.destination_address}\n"
        f"Категория авто: {offer.vehicle_category}\n"
        f"⏱ До заказчика: {eta_minutes}\n"
        f"{price_line}"
        f"⏳ Оффер действует до {offer.expires_at:%H:%M:%S} UTC"
    )


async def send_message(
    token: str,
    chat_id: int,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    timeout_seconds: float = 5.0,
) -> bool:
    """Отправляет сообщение через Bot API. Возвращает True при успехе.

    Любая ошибка сети или Telegram логируется и не пробрасывается наружу.
    """
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            response = await client.post(API_URL_TEMPLATE.format(token=token), json=payload)
        if response.status_code >= 400:
            logger.warning(
                "Telegram вернул %s для chat_id=%s: %s",
                response.status_code, chat_id, response.text[:200],
            )
            return False
        return True
    except Exception:
        logger.exception("Не удалось доставить сообщение в Telegram chat_id=%s", chat_id)
        return False


async def _deliver_offer(token: str, chat_id: int, offer: OfferNotification, timeout: float) -> None:
    try:
        ok = await send_message(
            token,
            chat_id,
            format_offer_message(offer),
            reply_markup=offer_keyboard(offer),
            timeout_seconds=timeout,
        )
    except Exception:
        logger.exception(
            "МС5: сбой доставки оффера assignment_id=%s в Telegram", offer.assignment_id
        )
        return
    if ok:
        logger.info(
            "МС5: оффер assignment_id=%s доставлен в Telegram chat_id=%s",
            offer.assignment_id, chat_id,
        )


def schedule_offer(token: str, chat_id: int, offer: OfferNotification, timeout: float) -> None:
    """Планирует фоновую доставку оффера, не дожидаясь результата."""
    task = asyncio.create_task(_deliver_offer(token, chat_id, offer, timeout))
    # Держим сильную ссылку, чтобы задачу не собрал сборщик до завершения.
    _PENDING_TASKS.add(task)
    task.add_done_callback(_PENDING_TASKS.discard)


_PENDING_TASKS: set[asyncio.Task] = set()
