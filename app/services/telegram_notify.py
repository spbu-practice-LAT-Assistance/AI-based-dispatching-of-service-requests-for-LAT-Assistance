"""Доставка уведомлений исполнителям, операторам и заказчикам через Telegram (модуль 5).

Бэкенд — единственный отправитель уведомлений. Если токен не задан
или у получателя нет привязанного chat_id, уведомление остаётся в log.
Отправка выполняется фоновой задачей и не блокирует каскад подбора:
сбой Telegram API не откатывает транзакцию модуля 2.

Формат callback_data кнопок оффера ("acc:" / "rej:") зафиксирован
совместно с contractor_bot (модуль 2) и является контрактом интерфейса.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

import httpx

from schemas.selection_contracts import OfferNotification

logger = logging.getLogger(__name__)

API_URL_TEMPLATE = "https://api.telegram.org/bot{token}/sendMessage"

ACCEPT_PREFIX = "acc"
REJECT_PREFIX = "rej"
OPERATOR_RESOLVE_PREFIX = "res"


def callback_data(prefix: str, offer: OfferNotification) -> str:
    """Callback-строка кнопки оффера; формат зафиксирован с contractor_bot."""
    # Два UUID превышают лимит 64 байта. Бот получает assignment_id
    # только из активных предложений отправителя на /contractors/me/active.
    return f"{prefix}:{offer.attempt_id}"


def operator_keyboard(case_id: str, request_id: str, *, answer_required: bool = False) -> dict[str, Any]:
    """Inline-клавиатура операторского случая: заявка и закрытие.

    Оператор смотрит полную карточку заявки и закрывает случай
    по итогам ручной обработки. Формат callback зафиксирован с operator_bot.
    """
    return {
        "inline_keyboard": [
            [
                {"text": "📋 Заявка", "callback_data": f"req:{request_id}"},
                *([] if answer_required else [
                    {"text": "✅ Закрыть", "callback_data": f"{OPERATOR_RESOLVE_PREFIX}:{case_id}"},
                ]),
            ]
        ]
    }


def format_operator_message(
    *,
    case_id: str,
    request_id: str,
    stage: str,
    reason: str,
    deadline: datetime | None = None,
    attempts_made: int | None = None,
    source_reason: str | None = None,
    missing_fields: list[str] | None = None,
    comment: str | None = None,
    context: dict | None = None,
) -> str:
    """Текст пуша об эскалации для оператора.

    context — сводка по заявке и исполнителю (collect_request_context);
    пустые значения не выводятся, чтобы оператор видел только суть.
    """
    lines = [
        "🚨 Эскалация требует оператора",
        f"Случай: {case_id}",
        f"Заявка: {request_id}",
        f"Стадия: {stage}",
        f"Причина: {reason}",
    ]
    if deadline is not None:
        lines.append(f"Дедлайн: {deadline:%Y-%m-%d %H:%M} UTC")
    if attempts_made is not None:
        lines.append(f"Попыток подбора: {attempts_made}")
    if source_reason:
        lines.append(f"Источник: {source_reason}")
    if missing_fields:
        lines.append("Уточнить поля: " + ", ".join(missing_fields))
    if comment:
        lines.append(f"Комментарий: {comment}")
    if source_reason == "operator_clarification" and missing_fields:
        import json
        template = json.dumps(dict.fromkeys(missing_fields), ensure_ascii=False)
        lines.append(f"Замените null значениями и отправьте команду целиком:\n/answer {case_id} {template}")
    if context:
        city = context.get("city")
        route = " → ".join(
            part for part in (context.get("location_address"), context.get("destination_address")) if part
        )
        summary = ", ".join(part for part in (city, route) if part)
        if summary:
            lines.append(f"Маршрут: {summary}")
        vehicle = context.get("vehicle")
        if vehicle:
            lines.append(f"Авто: {vehicle}")
        client = " ".join(
            part for part in (context.get("client_name"), context.get("client_phone")) if part
        )
        if client:
            lines.append(f"Клиент: {client}")
        raw_text = context.get("raw_text")
        if raw_text:
            lines.append(f"Текст: {raw_text}")
        contractor = context.get("contractor_name")
        if contractor:
            contact = " ".join(
                part for part in (contractor, context.get("contractor_phone")) if part
            )
            lines.append(f"Исполнитель: {contact}")
        assigned_price = context.get("assigned_price")
        if assigned_price is not None:
            lines.append(f"Цена заказа: {assigned_price:.0f} ₽")
    return "\n".join(lines)[:4096]


def offer_keyboard(offer: OfferNotification) -> dict[str, Any]:
    """Inline-клавиатура оффера: принять / отклонить."""
    return {
        "inline_keyboard": [
            [
                {"text": "Принять", "callback_data": callback_data(ACCEPT_PREFIX, offer)},
                {"text": "Отклонить", "callback_data": callback_data(REJECT_PREFIX, offer)},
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
        f"Ориентировочная стоимость: {offer.estimated_price:.0f} ₽\n"
        if offer.estimated_price is not None
        else ""
    )
    return (
        f"Новый заказ №{str(offer.request_id)[:8]}\n"
        f"Исполнитель: {offer.company_name}\n"
        f"Город: {offer.city}\n"
        f"Откуда: {offer.location_address}\n"
        f"Куда: {offer.destination_address}\n"
        f"Категория авто: {offer.vehicle_category}\n"
        f"До заказчика: {eta_minutes}\n"
        f"{price_line}"
        f"Оффер действует до {offer.expires_at:%H:%M:%S} UTC"
    )


# Понятные формулировки причин эскалации для сообщений заказчику.
CUSTOMER_REASON_LABELS = {
    "no_eligible_contractors": "не найдены подходящие исполнители",
    "candidates_exhausted": "все исполнители отклонили предложение",
    "sla_window_expired": "истекло время ожидания ответа",
    "provider_error": "временный сбой сервиса подбора",
    "execution_overdue": "исполнитель задерживает заказ",
    "needs_clarification": "нужно уточнить данные заявки",
}


def short_request_id(request_id) -> str:
    """Короткий номер заявки для пользовательских сообщений."""
    return str(request_id)[:8]


def format_customer_assigned_message(
    *,
    request_id,
    contractor_name: str | None = None,
    eta_minutes: int | None = None,
    price: float | None = None,
) -> str:
    """Текст пуша заказчику о назначении исполнителя.

    ETA и стоимость включаются только если их передал модуль 2.
    """
    who = f": {contractor_name}" if contractor_name else ""
    lines = [
        "✅ Исполнитель найден",
        f"По вашей заявке №{short_request_id(request_id)} назначен исполнитель{who}.",
    ]
    if eta_minutes is not None:
        lines.append(f"Прибудет примерно через {eta_minutes} мин.")
    if price is not None:
        lines.append(f"Согласованная стоимость: {price:.0f} ₽")
    return "\n".join(lines)


def format_customer_escalation_message(*, request_id, reason: str) -> str:
    """Текст пуша заказчику о передаче заявки оператору с понятной причиной."""
    label = CUSTOMER_REASON_LABELS.get(reason, "требуется участие оператора")
    return (
        "⚠️ Заявка передана оператору\n"
        f"Заявка №{short_request_id(request_id)} передана оператору.\n"
        f"Причина: {label}.\n"
        "Оператор свяжется с вами, если потребуются уточнения."
    )


def format_customer_completed_message(*, request_id) -> str:
    """Текст пуша заказчику о завершении заказа."""
    return (
        "🎉 Заказ завершён\n"
        f"Заявка №{short_request_id(request_id)} выполнена. "
        "Спасибо, что воспользовались сервисом!"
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


async def _deliver(
    token: str,
    chat_id: int,
    text: str,
    reply_markup: dict[str, Any] | None,
    timeout: float,
    label: str,
) -> None:
    try:
        ok = await send_message(
            token,
            chat_id,
            text,
            reply_markup=reply_markup,
            timeout_seconds=timeout,
        )
    except Exception:
        logger.exception("МС5: сбой доставки %s в Telegram chat_id=%s", label, chat_id)
        return
    if ok:
        logger.info("МС5: %s доставлено в Telegram chat_id=%s", label, chat_id)


def schedule_message(
    token: str,
    chat_id: int,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    timeout: float = 5.0,
    label: str = "сообщение",
) -> None:
    """Планирует фоновую доставку сообщения, не дожидаясь результата."""
    task = asyncio.create_task(_deliver(token, chat_id, text, reply_markup, timeout, label))
    # Держим сильную ссылку, чтобы задачу не собрал сборщик до завершения.
    _PENDING_TASKS.add(task)
    task.add_done_callback(_PENDING_TASKS.discard)


def schedule_offer(token: str, chat_id: int, offer: OfferNotification, timeout: float) -> None:
    """Планирует фоновую доставку оффера, не дожидаясь результата."""
    schedule_message(
        token,
        chat_id,
        format_offer_message(offer),
        reply_markup=offer_keyboard(offer),
        timeout=timeout,
        label=f"оффер assignment_id={offer.assignment_id}",
    )


def schedule_operator_messages(
    token: str,
    chat_ids: list[int],
    text: str,
    reply_markup: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> None:
    """Планирует доставку эскалации всем операторским чатам."""
    for chat_id in chat_ids:
        schedule_message(token, chat_id, text, reply_markup=reply_markup, timeout=timeout, label="эскалация оператору")


_PENDING_TASKS: set[asyncio.Task] = set()
