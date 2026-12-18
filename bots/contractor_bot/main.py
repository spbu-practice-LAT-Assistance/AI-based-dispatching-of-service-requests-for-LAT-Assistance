"""Telegram-интерфейс исполнителя. Состояние заказов хранится только в бэкенде."""

import asyncio
import logging
import os
from datetime import datetime, timezone
from uuid import UUID

import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, Message, ReplyKeyboardMarkup,
)

from .api import ApiError, ContractorAPI

router = Router()
router.message.filter(F.chat.type == "private")

ACTIVE = "📋 Мои заказы"
ON = "🟢 Выйти на линию"
OFF = "⚪ Завершить смену"
MENU = ReplyKeyboardMarkup(keyboard=[
    [KeyboardButton(text=ACTIVE)],
    [KeyboardButton(text=ON), KeyboardButton(text=OFF)],
], resize_keyboard=True)
CONTACT = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="Поделиться своим номером", request_contact=True)]],
    resize_keyboard=True, one_time_keyboard=True,
)
ERRORS = {
    "contractor_not_bound": "Сначала привяжите свой аккаунт через /start.",
    "contractor_not_found": "Исполнитель не найден. Проверьте данные у диспетчера.",
    "ambiguous_phone": "У нескольких исполнителей один номер. Обратитесь к диспетчеру.",
    "chat_already_bound": "Этот чат уже привязан к другому исполнителю.",
    "contractor_already_bound": "Исполнитель уже привязан к другому чату. Обратитесь к диспетчеру.",
    "invalid_input": "Проверьте введённые данные.",
    "attempt_expired": "Время ответа истекло. Проверьте /active.",
    "attempt_not_active": "Предложение уже обработано, просрочено или недоступно вам. Проверьте /active.",
    "contractor_unavailable": "Проверьте, что вы на линии и можете взять ещё один заказ.",
    "assignment_not_active": "У вас нет такого активного заказа. Проверьте /active.",
    "completion_conflict": "Не удалось завершить заказ. Проверьте /active и свяжитесь с диспетчером.",
    "service_unavailable": "Нет ответа от сервиса. Проверьте результат через /active перед повтором.",
}


def error_text(exc: ApiError) -> str:
    return ERRORS.get(exc.code, "Действие недоступно. Обновите список через /active.")


def buttons(*items: tuple[str, str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=text, callback_data=data) for text, data in items
    ]])


def finish_button(assignment_id: str) -> InlineKeyboardMarkup:
    return buttons(("Завершить заказ", f"finish:{assignment_id}"))


def profile(data: dict) -> str:
    if data.get("contractor_count", 1) > 1:
        return (
            f"{data['name']}\nНа линии: {data['available_count']}\n"
            "Кнопки смены действуют на всех исполнителей этого чата."
        )
    status = "🟢 На линии" if data["is_available"] else "⚪ Смена завершена"
    return f"{data['name']}\n{status}"


def card(data: dict) -> str:
    offer = "attempt_id" in data
    heading = "Предложение" if offer else "В работе"
    lines = [
        f"{heading} №{data['request_id'][:8]} · {data['city']}",
        f"Исполнитель: {data['contractor_name']}",
        f"Откуда: {data['location_address']}",
        f"Куда: {data['destination_address']}",
        f"Авто: {data['vehicle_category']}",
    ]
    price = data.get("estimated_price" if offer else "assigned_price")
    if price is not None:
        lines.append(f"Стоимость: {price:.0f} ₽")
    if offer:
        eta = data.get("eta_to_pickup_seconds")
        if eta is not None:
            lines.append(f"До заказчика: ~{max(1, round(eta / 60))} мин")
        deadline = datetime.fromisoformat(data["expires_at"]).astimezone(timezone.utc)
        lines.append(f"Ответьте до {deadline:%H:%M:%S} UTC")
    return "\n".join(lines)


async def show_orders(message: Message, state: dict) -> None:
    offers, jobs = state["offers"], state["active_assignments"]
    await message.answer(
        f"{profile(state)}\nПредложений: {len(offers)} · В работе: {len(jobs)}",
        reply_markup=MENU,
    )
    for offer in offers:
        attempt = offer["attempt_id"]
        await message.answer(card(offer), reply_markup=buttons(
            ("✅ Принять", f"acc:{attempt}"), ("❌ Отклонить", f"rej:{attempt}"),
        ))
    for job in jobs:
        await message.answer(card(job), reply_markup=finish_button(job["assignment_id"]))


@router.message(CommandStart())
@router.message(Command("active"))
@router.message(F.text == ACTIVE)
async def orders(message: Message, api: ContractorAPI) -> None:
    try:
        state = await api.active(message.chat.id)
    except ApiError as exc:
        if exc.code != "contractor_not_bound":
            await message.answer(error_text(exc))
            return
        text = (
            f"ID этого чата: {message.chat.id}\n"
            "Для привязки отправьте свой контакт кнопкой ниже. Номер должен быть в базе исполнителей."
        )
        await message.answer(text, reply_markup=CONTACT)
        return
    await show_orders(message, state)


@router.message(F.contact)
async def bind(message: Message, api: ContractorAPI) -> None:
    if message.contact.user_id != message.from_user.id:
        await message.answer("Отправьте свой контакт кнопкой ниже.", reply_markup=CONTACT)
        return
    try:
        data = await api.bind(message.chat.id, phone=message.contact.phone_number)
    except ApiError as exc:
        await message.answer(error_text(exc))
        return
    await message.answer(f"Чат привязан: {data['name']}. Текущие заказы — /active.", reply_markup=MENU)


@router.message(F.text.in_({ON, OFF}))
async def shift(message: Message, api: ContractorAPI) -> None:
    try:
        data = await api.availability(message.chat.id, message.text == ON)
    except ApiError as exc:
        await message.answer(error_text(exc))
        return
    await message.answer(profile(data), reply_markup=MENU)


@router.callback_query()
async def handle_button(query: CallbackQuery, api: ContractorAPI) -> None:
    message = query.message
    if not isinstance(message, Message) or message.chat.type != "private" or message.chat.id != query.from_user.id:
        await query.answer("Откройте личный чат с ботом.", show_alert=True)
        return

    action, _, value = (query.data or "").partition(":")
    try:
        identifier = str(UUID(value))
    except ValueError:
        await query.answer("Обновите список через /active.", show_alert=True)
        return

    chat = message.chat.id
    try:
        if action in ("acc", "rej"):
            accepted = action == "acc"
            result = await api.respond(chat, identifier, accept=accepted)
            label = "✅ Заказ принят" if accepted else "Предложение отклонено"
            markup = finish_button(result["id"]) if accepted else None
        elif action == "finish":
            await query.answer()
            await message.edit_reply_markup(reply_markup=buttons(
                ("Подтвердить завершение", f"done:{identifier}"), ("Отмена", f"back:{identifier}"),
            ))
            return
        elif action == "back":
            await query.answer()
            await message.edit_reply_markup(reply_markup=finish_button(identifier))
            return
        elif action == "done":
            await api.complete(chat, identifier)
            label, markup = "✅ Заказ завершён", None
        else:
            await query.answer("Обновите список через /active.", show_alert=True)
            return
    except ApiError as exc:
        await query.answer(error_text(exc), show_alert=True)
        return
    except TelegramBadRequest:
        # Повторный клик по уже изменённой карточке.
        return

    try:
        await query.answer(label)
        await message.edit_text(f"{message.text or ''}\n\n{label}", reply_markup=markup)
    except TelegramBadRequest:
        # Бэкенд уже выполнил действие. Повторять POST нельзя.
        await message.answer(f"{label}. Обновите список через /active.")


@router.message()
async def help_message(message: Message) -> None:
    await message.answer("Привязка и меню — /start. Предложения и текущие заказы — /active.")


async def main() -> None:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        logging.warning("Для запуска contractor-bot задайте TELEGRAM_CONTRACTOR_BOT_TOKEN")
        return
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    async with Bot(token) as bot, httpx.AsyncClient(
        base_url=os.getenv("API_BASE", "http://app:8000"), timeout=5.0,
    ) as client:
        await bot.set_my_commands([
            BotCommand(command="start", description="Привязка и меню смены"),
            BotCommand(command="active", description="Предложения и активные заказы"),
        ])
        await dispatcher.start_polling(bot, api=ContractorAPI(client), close_bot_session=False)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())
