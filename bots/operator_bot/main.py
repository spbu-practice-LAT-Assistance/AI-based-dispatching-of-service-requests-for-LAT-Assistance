"""operator_bot: Telegram-интерфейс оператора (модуль 5).

Уведомления об эскалациях присылает бэкенд. Бот принимает команды
и нажатия кнопок и работает с API диспетчеризации по HTTP.
Оператор полностью работает из Telegram: смотрит заявки
и закрывает случаи по итогам обработки.

Команды:
    /start   — приветствие и список команд
    /queue   — очередь активных эскалаций
    /status <id заявки> — статус заявки

Кнопки случаев:
    📋 Заявка — полная карточка заявки
    ✅ Закрыть — закрыть случай по итогам обработки
"""

import asyncio
import json
import logging
import os
import sys
import uuid

import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("operator_bot")

API_BASE = os.getenv("API_BASE", "http://app:8000").rstrip("/")
TOKEN = os.getenv("BOT_TOKEN", "").strip()
OPERATOR_CHATS = set(json.loads(os.getenv("TELEGRAM_OPERATOR_CHAT_IDS") or "[]"))

if not TOKEN:
    log.error("Укажите TELEGRAM_OPERATOR_BOT_TOKEN в .env для запуска бота оператора через Compose")
    sys.exit(1)

bot = Bot(token=TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

class ApiError(Exception):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"API вернул {status_code}")


async def api_get(path: str) -> dict:
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(f"{API_BASE}{path}")
    if response.status_code >= 400:
        raise ApiError(response.status_code)
    return response.json()


async def api_post(path: str) -> None:
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(f"{API_BASE}{path}")
    if response.status_code >= 400:
        raise ApiError(response.status_code)


def case_keyboard(case: dict) -> InlineKeyboardMarkup:
    if (case.get("details") or {}).get("source_reason") == "operator_clarification":
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📋 Заявка", callback_data=f"req:{case['request_id']}"),
        ]])
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📋 Заявка", callback_data=f"req:{case['request_id']}"
                ),
                InlineKeyboardButton(text="✅ Закрыть", callback_data=f"res:{case['id']}"),
            ]
        ]
    )


def format_case(case: dict) -> str:
    reason = case.get("violation_reason") or "unknown"
    lines = [
        "⚠️ Эскалация требует оператора",
        f"Случай: {case['id']}",
        f"Заявка: {case['request_id']}",
        f"Стадия: {case['stage']}",
        f"Причина: {reason}",
    ]
    deadline = case.get("deadline")
    if deadline:
        lines.append(f"Дедлайн: {deadline}")
    details = case.get("details") or {}
    attempts = details.get("attempts_made")
    if attempts is not None:
        lines.append(f"Попыток подбора: {attempts}")
    missing = details.get("missing_fields")
    if missing:
        lines.append("Не хватает полей: " + ", ".join(str(field) for field in missing))
    if details.get("comment"):
        lines.append(f"Комментарий: {details['comment']}")
    lines.append(f"Запросить уточнение у клиента: /ask {case['id']} Ваш вопрос")
    if details.get("source_reason") == "operator_clarification" and missing:
        lines.append("Замените null значениями и отправьте команду целиком:")
        lines.append(f"/answer {case['id']} {json.dumps(dict.fromkeys(missing), ensure_ascii=False)}")
    return "\n".join(lines)


REQUEST_FIELD_LABELS = {
    "client_name": "Имя клиента",
    "client_phone": "Телефон клиента",
    "service_type": "Тип услуги",
    "vehicle_category": "Категория авто",
    "vehicle_brand": "Марка",
    "vehicle_model": "Модель",
    "vehicle_license_plate": "Госномер",
    "issue_type": "Тип проблемы",
    "issue_description": "Описание проблемы",
    "city": "Город",
    "location_address": "Адрес подачи",
    "destination_address": "Адрес назначения",
    "raw_text": "Исходный текст",
}


def format_request_card(data: dict) -> str:
    lines = [
        f"📋 Заявка: {data.get('id')}",
        f"Статус: {data.get('status')}",
        f"Ревизия: {data.get('revision')}",
        f"Приоритет: {data.get('priority')}",
    ]
    for key, label in REQUEST_FIELD_LABELS.items():
        value = data.get(key)
        if value:
            lines.append(f"{label}: {value}")
    missing = data.get("missing_fields") or []
    if missing:
        lines.append("Не хватает полей: " + ", ".join(str(field) for field in missing))
    if data.get("updated_at"):
        lines.append(f"Обновлена: {data['updated_at']}")
    return "\n".join(lines)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "Бот оператора диспетчеризации.\n"
        "Эскалации приходят сюда автоматически.\n\n"
        "Команды:\n"
        "/queue — очередь активных эскалаций\n"
        "/status <id заявки> — статус заявки\n"
        "/ask <id случая> <вопрос> — написать клиенту по эскалации"
    )


@router.message(Command("ask"))
async def cmd_ask(message: Message) -> None:
    if message.chat.id not in OPERATOR_CHATS:
        await message.answer("Этот чат не настроен для ответов оператора")
        return
    try:
        _, identifier, question = (message.text or "").split(maxsplit=2)
        case_id = uuid.UUID(identifier)
        if not question.strip() or len(question) > 3000:
            raise ValueError
    except ValueError:
        await message.answer("Используйте /ask <id случая> <вопрос до 3000 символов>")
        return
    notice = "Не удалось доставить вопрос клиенту. Попробуйте ещё раз"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                f"{API_BASE}/api/v1/escalations/{case_id}/message",
                json={"sender": "operator", "chat_id": message.chat.id, "text": question},
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
        if response.is_success:
            notice = "Вопрос доставлен клиенту"
        elif response.status_code in {404, 409}:
            notice = "Проверьте, активна ли эскалация и привязан ли клиентский чат"
    except httpx.RequestError:
        pass
    await message.answer(notice)


@router.message(Command("answer"))
async def cmd_answer(message: Message) -> None:
    if message.chat.id not in OPERATOR_CHATS:
        await message.answer("Этот чат не настроен для ответов оператора.")
        return
    try:
        _, identifier, raw = (message.text or "").split(maxsplit=2)
        case_id = uuid.UUID(identifier)
        values = json.loads(raw, parse_constant=lambda _: None)
        if not isinstance(values, dict):
            raise ValueError
    except ValueError:
        await message.answer("Используйте шаблон /answer из очереди. Укажите все значения в формате JSON.")
        return
    try:
        async with httpx.AsyncClient(timeout=65) as client:
            response = await client.post(f"{API_BASE}/api/v1/escalations/{case_id}/answer", json={"values": values})
    except (httpx.HTTPError, ValueError):
        await message.answer("Ответ не подтверждён. Проверьте /queue и статус заявки.")
        return
    if response.status_code == 422:
        detail = response.json().get("detail")
        fields = detail.get("fields") if isinstance(detail, dict) else None
        await message.answer("Проверьте поля и отправьте весь ответ заново. " + ", ".join(fields or [])[:500])
    elif response.status_code in (404, 409):
        await message.answer("Случай устарел или уже обработан. Обновите /queue.")
    elif response.is_success:
        await message.answer(f"Ответ принят. Результат подбора: {response.json()['status']}")
    else:
        await message.answer("Не удалось подтвердить подбор. Проверьте /queue и статус заявки.")


@router.message(Command("queue"))
async def cmd_queue(message: Message) -> None:
    try:
        data = await api_get("/api/v1/escalations")
    except ApiError:
        await message.answer("Не удалось получить очередь: API недоступен")
        return
    cases = data.get("cases", [])
    if not cases:
        await message.answer("Активных эскалаций нет")
        return
    for case in cases:
        await message.answer(format_case(case), reply_markup=case_keyboard(case))


@router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("Укажите id заявки: /status <id>")
        return
    request_id = parts[1].strip()
    try:
        data = await api_get(f"/api/v1/requests/{request_id}")
    except ApiError as exc:
        if exc.status_code == 404:
            await message.answer("Заявка не найдена")
        else:
            await message.answer("Не удалось получить заявку: API недоступен")
        return
    await message.answer(format_request_card(data))


@router.callback_query(F.data.startswith("req:"))
async def cb_request(callback: CallbackQuery) -> None:
    request_id = callback.data.split(":", 1)[1]
    try:
        data = await api_get(f"/api/v1/requests/{request_id}")
    except ApiError as exc:
        await callback.answer(
            "Заявка не найдена" if exc.status_code == 404 else "Ошибка API"
        )
        return
    await callback.message.answer(format_request_card(data))
    await callback.answer()


@router.callback_query(F.data.startswith("res:"))
async def cb_resolve(callback: CallbackQuery) -> None:
    case_id = callback.data.split(":", 1)[1]
    try:
        await api_post(f"/api/v1/escalations/{case_id}/resolve")
    except ApiError as exc:
        if exc.status_code == 409:
            await callback.answer("Случай уже закрыт")
        elif exc.status_code == 404:
            await callback.answer("Случай не найден")
        else:
            await callback.answer("Ошибка API, попробуйте позже")
        return
    if callback.message:
        await callback.message.edit_text(
            f"{callback.message.text}\n\n✅ Закрыто оператором"
        )
    await callback.answer("Закрыто")


async def main() -> None:
    log.info("operator_bot запущен, API: %s", API_BASE)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
