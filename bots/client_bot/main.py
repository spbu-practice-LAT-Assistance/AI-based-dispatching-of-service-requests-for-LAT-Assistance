import asyncio
import logging
import os
from uuid import UUID, uuid4

import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

router = Router()
log = logging.getLogger("client_bot")

FIELDS = {
    "service_type": ("Вид услуги", "Бот ЛАТ Ассистанс. Выберите вид желаемой услуги:"),
    "city": ("Город", "В каком городе нужна эвакуация?"),
    "location_address": ("Адрес подачи", 'Укажите адрес, куда нужно подать эвакуатор (например, "Садовая улица, 15")'),
    "pickup_point": (
        "Точка подачи",
        "Отправьте точку подачи через «Скрепка -> Геопозиция». "
        "Если вы рядом с машиной, нажмите «Отправить своё местоположение»",
    ),
    "destination_address": ("Адрес назначения", 'Укажите адрес, куда нужно отвезти автомобиль (например, "Невский проспект, 10")'),
    "destination_point": (
        "Точка назначения",
        "Отправьте конечную точку доставки через «Скрепка -> Геопозиция»",
    ),
    "vehicle_category": ("Категория авто", "Выберите категорию автомобиля"),
    "wheels_locked": ("Колёса заблокированы", "Колёса автомобиля заблокированы?"),
    "access_restricted": ("Подъезд ограничен", "Есть ограничения для подъезда эвакуатора?"),
    "raw_text": ("Комментарий", "При желании дополните заявку текстом или нажмите «Пропустить»"),
}
CHOICES = {
    "service_type": {"towing": "Городская эвакуация"},
    "vehicle_category": {
        "passenger_car": "Легковой автомобиль",
        "light_commercial": "Лёгкий коммерческий автомобиль",
        "truck": "Грузовой автомобиль",
    },
    "wheels_locked": {"yes": "Да", "no": "Нет"},
    "access_restricted": {"yes": "Да", "no": "Нет"},
    "raw_text": {"skip": "Пропустить"},
}
VEHICLE_CATEGORY_ALIASES = {
    "легковой автомобиль": "passenger_car",
    "легковая машина": "passenger_car",
    "легковое авто": "passenger_car",
    "легковой": "passenger_car",
    "легковая": "passenger_car",
    "легкий коммерческий автомобиль": "light_commercial",
    "легкий коммерческий транспорт": "light_commercial",
    "грузовой автомобиль": "truck",
    "грузовая машина": "truck",
    "грузовик": "truck",
}
POINTS = {"pickup_point", "destination_point"}
FLAGS = {"wheels_locked", "access_restricted"}
ADDRESS_POINTS = {"location_address": "pickup_point", "destination_address": "destination_point"}
REQUEST_PATH = "/api/v1/requests"
OPERATOR_MESSAGE_PREFIX = "Уточнение оператора №"
TEXT_PROMPT = (
    "Опишите заявку одним сообщением. Укажите город, нужную услугу, категорию автомобиля, "
    "заблокированы ли колёса и есть ли ограничения подъезда. "
    "Адреса и точки на карте нужно будет указать отдельно"
)
EDITABLE = {"new", "parsed", "needs_clarification", "processing_error"}
SENT = {
    "searching": "Ищем исполнителя...",
    "dispatching": "Ищем исполнителя...",
    "assigned": "Исполнитель подтвердил заказ!",
    "in_progress": "Заказ выполняется",
    "completed": "Заказ завершён",
    "cancelled": "Заявка отменена",
    "escalated": "Заявка передана на разбор оператору",
}
FIELD_NAMES = {
    "pickup_location": "адрес и точка подачи",
    "destination_location": "адрес и точка назначения",
    "equipment_requirements": "оборудование для погрузки",
    "execution_conditions.wheels_locked": "состояние колёс",
    "execution_conditions.access_restricted": "ограничения подъезда",
}


class Application(StatesGroup):
    active = State()


def keyboard(token: str, items: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"client:{token}:{action}")]
        for action, label in items
    ])


def missing_fields(draft: dict) -> list[str]:
    return [field for field in FIELDS if field != "raw_text" and field not in draft]


async def prompt(
    message: Message, state: FSMContext, field: str, *, remove_location_keyboard: bool = False,
) -> None:
    token = uuid4().hex[:12]
    await state.update_data(screen="question", field=field, token=token)
    options = CHOICES.get(field)
    markup = keyboard(token, list(options.items())) if options else None
    if field == "pickup_point":
        markup = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="Отправить своё местоположение", request_location=True)]],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
    elif field in POINTS:
        markup = keyboard(token, [("skip_point", "Пропустить")])
    elif remove_location_keyboard and markup is None:
        markup = ReplyKeyboardRemove()
    await message.answer(FIELDS[field][1], reply_markup=markup)
    if field == "pickup_point":
        await message.answer(
            "Если отправить точку не получается, её можно пропустить",
            reply_markup=keyboard(token, [("skip_point", "Пропустить")]),
        )


async def review(
    message: Message, state: FSMContext, notice: str = "", *, remove_location_keyboard: bool = False,
) -> None:
    data = await state.get_data()
    draft = data["draft"]
    heading = "Проверьте заявку перед отправкой:"
    lines = [] if remove_location_keyboard else [heading]
    for field, (label, _) in FIELDS.items():
        value = draft.get(field)
        if value is None:
            if field in POINTS and field in draft:
                value = "Пропущено — уточнит оператор"
            else:
                value = "Без комментария" if field == "raw_text" else "⚠️ Не указано"
        elif field in POINTS:
            value = f"{value[0]:.5f}, {value[1]:.5f}"
        elif field in FLAGS:
            value = "Да" if value else "Нет"
        else:
            value = CHOICES.get(field, {}).get(value, value) or "Без комментария"
        if field == "raw_text" and len(value) > 400:
            value = value[:400] + "…"
        lines.append(f"{label}: {value}")
    token = uuid4().hex[:12]
    await state.update_data(screen="review", token=token, field=None, fill_missing=False)
    if notice:
        await message.answer(notice)
    if remove_location_keyboard:
        await message.answer(heading, reply_markup=ReplyKeyboardRemove())
    if data.get("text_parse_failed"):
        actions = [("retry_text", "Повторить разбор"), ("manual", "Заполнить вручную")]
    else:
        actions = (
            [("fill", "Заполнить пропуски")] if missing_fields(draft)
            else [("submit", "Отправить заявку")]
        )
        actions.append(("edit", "Изменить"))
    if data.get("request_id"):
        if not data.get("cancel_unavailable"):
            actions.append(("cancel", "Отменить заявку и начать заново"))
    elif not data.get("submission_started"):
        actions.append(("reset", "Сбросить черновик"))
    await message.answer("\n".join(lines), reply_markup=keyboard(token, actions))


async def save_answer(message: Message, state: FSMContext, field: str, value) -> None:
    data = await state.get_data()
    draft = data["draft"]
    if draft.get(field) != value:
        if field == "city":
            for key in (*ADDRESS_POINTS, *POINTS):
                draft.pop(key, None)
        elif field in ADDRESS_POINTS:
            draft.pop(ADDRESS_POINTS[field], None)
    draft[field] = value
    await state.update_data(draft=draft)
    remove_location_keyboard = field == "pickup_point"
    if data.get("mode") == "text":
        next_field = next(iter(missing_fields(draft)), None) if data.get("fill_missing") else None
    else:
        next_field = next((name for name in FIELDS if name not in draft), None)
    if next_field is not None:
        await prompt(message, state, next_field, remove_location_keyboard=remove_location_keyboard)
    else:
        await review(message, state, remove_location_keyboard=remove_location_keyboard)


def request_payload(draft: dict) -> dict:
    pickup_lat, pickup_lon = draft["pickup_point"] or (None, None)
    destination_lat, destination_lon = draft["destination_point"] or (None, None)
    return {
        "service_type": draft["service_type"],
        "city": draft["city"],
        "location_address": draft["location_address"],
        "location_lat": pickup_lat,
        "location_lon": pickup_lon,
        "destination_address": draft["destination_address"],
        "destination_lat": destination_lat,
        "destination_lon": destination_lon,
        "vehicle_category": draft["vehicle_category"],
        "execution_conditions": {field: draft[field] for field in sorted(FLAGS)},
        "raw_text": draft.get("raw_text"),
    }


async def register_request(
    message: Message, api: httpx.AsyncClient, external_id: str, payload: dict,
) -> httpx.Response:
    return await api.post(REQUEST_PATH, json={
        **payload,
        "source_channel": "chat",
        "external_id": f"client-bot:{external_id}",
        "telegram_chat_id": message.chat.id,
    })


async def parse_text(message: Message, state: FSMContext, api: httpx.AsyncClient) -> None:
    data = await state.get_data()
    draft = data["draft"]
    request_id = data.get("request_id")
    await message.answer("Разбираем текст заявки")
    try:
        if request_id is None:
            payload = {"raw_text": draft["raw_text"]}
            response = await register_request(message, api, data["external_id"], payload)
            request_id = response.raise_for_status().json()["id"]
            await state.update_data(request_id=request_id, stored_payload=payload)
        response = await api.post(f"{REQUEST_PATH}/{request_id}/parse")
        record = response.raise_for_status().json()
    except (httpx.HTTPError, ValueError):
        await state.update_data(text_parse_failed=True)
        await review(message, state, "Не удалось разобрать текст. Попробуйте ещё раз или заполните заявку вручную")
        return

    service_type = record.get("service_type")
    if service_type in CHOICES["service_type"]:
        draft["service_type"] = service_type
    category = record.get("vehicle_category")
    if isinstance(category, str):
        category = " ".join(category.casefold().replace("ё", "е").split())
        category = VEHICLE_CATEGORY_ALIASES.get(category, category)
        if category in CHOICES["vehicle_category"]:
            draft["vehicle_category"] = category
    if record.get("city"):
        draft["city"] = record["city"]
    conditions = record.get("execution_conditions") or {}
    for field in FLAGS:
        if isinstance(conditions.get(field), bool):
            draft[field] = conditions[field]
    await state.update_data(draft=draft, text_parse_failed=False)
    await review(message, state, "Проверьте распознанные данные и заполните отмеченные поля")


def validation_message(record: dict) -> str:
    fields = record.get("missing_fields") or []
    reasons = {item["code"] for item in record.get("blocking_reasons") or []}
    if "equipment_requirements" in fields or any(code.startswith("equipment_") for code in reasons):
        conditions = record.get("execution_conditions") or {}
        if conditions.get("access_restricted") is True:
            return (
                "Подъезд эвакуатора ограничен. Сервис не смог подтвердить, что погрузка возможна "
                "в этих условиях. Автоматический подбор не запущен"
            )
        if conditions.get("wheels_locked") is True:
            return (
                "Колёса автомобиля заблокированы. Для погрузки нужно подтвердить наличие "
                "подходящего оборудования. Автоматический подбор не запущен"
            )
        return "Текущая проверка не подтвердила возможность погрузки. Автоматический подбор пока не начался"
    labels = [FIELD_NAMES.get(field, FIELDS.get(field, (None,))[0]) for field in fields]
    names = ", ".join(dict.fromkeys(label for label in labels if label))
    if names:
        return f"Проверьте поля: {names}. Нажмите «Изменить», чтобы исправить нужный ответ"
    return "Проверьте данные заявки и условия погрузки. Автоматический подбор пока не начался"


async def submit(message: Message, state: FSMContext, api: httpx.AsyncClient) -> None:
    data = await state.get_data()
    if missing_fields(data["draft"]) or data.get("text_parse_failed"):
        await review(message, state, "Заполните отмеченные поля перед отправкой")
        return
    payload = request_payload(data["draft"])
    request_id = data.get("request_id")
    try:
        if request_id is None:
            response = await register_request(message, api, data["external_id"], payload)
            if response.status_code == 409 and response.json().get("detail") == "external_id_conflict":
                await review(message, state, "Эта заявка уже сохранена. Повторная отправка не создаст копию")
                return
            record = response.raise_for_status().json()
            request_id = record["id"]
            await state.update_data(request_id=request_id, stored_payload=payload)
            await message.answer(f"Заявка №{request_id} сохранена. Проверяем данные")
        else:
            response = await api.get(f"{REQUEST_PATH}/{request_id}")
            record = response.raise_for_status().json()
            if record["status"] in SENT:
                await state.clear()
                await message.answer(f"Заявка №{request_id}. {SENT[record['status']]}")
                return
            if payload != data["stored_payload"]:
                if record["status"] not in EDITABLE:
                    await review(message, state, "Заявка уже обрабатывается, попробуйте чуть позже")
                    return
                response = await api.patch(f"{REQUEST_PATH}/{request_id}", json={
                    **payload, "expected_revision": record["revision"],
                })
                record = response.raise_for_status().json()
                await state.update_data(stored_payload=payload)

        if record["status"] not in {"parsed", "needs_clarification"} or (
            record.get("validated_revision") != record["revision"]
        ):
            response = await api.post(f"{REQUEST_PATH}/{request_id}/parse")
            record = response.raise_for_status().json()
        if record["status"] != "parsed":
            await review(message, state, validation_message(record))
            return

        response = await api.post(f"{REQUEST_PATH}/{request_id}/assign")
        response.raise_for_status()
        assignment = response.json()
        if response.status_code == 202:
            result = "Заявка передана оператору для уточнения"
        else:
            result = SENT.get(assignment.get("status"), "Заявка принята в обработку")
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code == 422:
            notice = "Проверьте данные заявки. Нажмите «Изменить», чтобы исправить нужный ответ"
        elif code == 409:
            notice = "Состояние заявки изменилось, повторите проверку чуть позже"
        else:
            notice = "Сервис сейчас не подтвердил обработку, попробуйте чуть позже"
        await review(message, state, notice)
        return
    except (httpx.RequestError, ValueError):
        await review(message, state, "Сервис не подтвердил ответ, попробуйте чуть позже")
        return

    await state.clear()
    await message.answer(f"Заявка №{request_id}. {result}")


async def new_draft(message: Message, state: FSMContext) -> None:
    token = uuid4().hex[:12]
    await state.set_state(Application.active)
    await state.set_data({"draft": {}, "external_id": uuid4().hex, "screen": "mode", "token": token})
    await message.answer(
        "Бот ЛАТ Ассистанс. Как хотите заполнить заявку?",
        reply_markup=keyboard(token, [("guided", "Заполнить по шагам"), ("text", "Описать текстом")]),
    )


async def cancel_and_restart(
    message: Message, state: FSMContext, api: httpx.AsyncClient, request_id: str,
) -> None:
    try:
        response = await api.delete(f"{REQUEST_PATH}/{request_id}")
        if response.status_code == 409:
            await state.update_data(cancel_unavailable=True)
            await review(message, state, "Заявку уже нельзя отменить через бота")
            return
        response.raise_for_status()
        if response.json().get("status") != "cancelled":
            raise ValueError
    except (httpx.HTTPError, ValueError):
        await review(message, state, "Сервис не подтвердил отмену заявки. Попробуйте ещё раз")
        return

    await message.answer(f"Заявка №{request_id} отменена")
    await new_draft(message, state)


@router.message(CommandStart(), F.chat.type == "private")
async def start(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    if not data.get("draft") and not data.get("request_id"):
        await new_draft(message, state)
    elif not data.get("submission_started") and not data.get("request_id"):
        token = uuid4().hex[:12]
        await state.update_data(screen="draft_menu", token=token)
        await message.answer(
            "Продолжить заполнение заявки или начать заново?",
            reply_markup=keyboard(token, [("resume", "Продолжить"), ("reset", "Сбросить черновик")]),
        )
    elif data.get("field"):
        await prompt(message, state, data["field"])
    else:
        await review(message, state)


@router.callback_query(Application.active, F.data.startswith("client:"))
async def choose(callback: CallbackQuery, state: FSMContext, api: httpx.AsyncClient) -> None:
    _, token, action = callback.data.split(":", 2)
    data = await state.get_data()
    message = callback.message
    if not isinstance(message, Message) or message.chat.type != "private" or token != data.get("token"):
        await callback.answer("Используйте кнопки в последнем сообщении от бота")
        return
    await callback.answer()
    screen = data["screen"]
    if screen == "mode" and action == "guided":
        await state.update_data(mode="guided")
        await prompt(message, state, next(iter(FIELDS)))
    elif screen == "mode" and action == "text":
        await state.update_data(mode="text", screen="text_input", token=None)
        await message.answer(TEXT_PROMPT)
    elif (
        screen in {"review", "draft_menu"} and action == "reset"
        and not data.get("submission_started") and not data.get("request_id")
    ):
        await message.answer("Черновик сброшен", reply_markup=ReplyKeyboardRemove())
        await new_draft(message, state)
    elif screen == "draft_menu" and action == "resume":
        if data.get("field"):
            await prompt(message, state, data["field"])
        else:
            await review(message, state)
    elif screen == "review" and action == "cancel" and data.get("request_id") and not data.get("cancel_unavailable"):
        await state.update_data(token=None)
        await cancel_and_restart(message, state, api, data["request_id"])
    elif screen == "review" and action == "submit":
        await state.update_data(token=None, submission_started=True)
        await submit(message, state, api)
    elif screen == "review" and action == "retry_text" and data.get("text_parse_failed"):
        await parse_text(message, state, api)
    elif screen == "review" and action == "manual" and data.get("text_parse_failed"):
        draft = data["draft"]
        draft["raw_text"] = None
        await state.update_data(draft=draft, text_parse_failed=False, fill_missing=True)
        await prompt(message, state, missing_fields(draft)[0])
    elif screen == "review" and action == "fill":
        fields = missing_fields(data["draft"])
        if fields:
            await state.update_data(fill_missing=True)
            await prompt(message, state, fields[0])
    elif screen == "review" and action == "edit":
        token = uuid4().hex[:12]
        await state.update_data(screen="edit", token=token)
        await message.answer(
            "Что хотите изменить?",
            reply_markup=keyboard(token, [
                *((field, label) for field, (label, _) in FIELDS.items()),
                ("back", "Вернуться к заявке"),
            ]),
        )
    elif screen == "edit" and action == "back":
        await review(message, state)
    elif screen == "edit" and action in FIELDS:
        await prompt(message, state, action)
    elif screen == "question":
        field = data["field"]
        if field in POINTS and action == "skip_point":
            await save_answer(message, state, field, None)
        elif action in CHOICES.get(field, {}):
            value = action == "yes" if field in FLAGS else None if action == "skip" else action
            await save_answer(message, state, field, value)


@router.callback_query(F.data.startswith("client:"))
async def old_button(callback: CallbackQuery) -> None:
    await callback.answer("Начните новую заявку командой /start")


@router.message(F.chat.type == "private", F.reply_to_message.text.startswith(OPERATOR_MESSAGE_PREFIX))
async def reply_to_operator(message: Message, bot: Bot, api: httpx.AsyncClient) -> None:
    original = message.reply_to_message
    if not original.from_user or original.from_user.id != bot.id:
        return
    try:
        case_id = UUID(original.text.splitlines()[0].removeprefix(OPERATOR_MESSAGE_PREFIX))
    except ValueError:
        return
    if message.location is not None:
        text = f"Геопозиция: {message.location.latitude}, {message.location.longitude}"
    else:
        text = (message.text or "").strip()
    if not text or len(text) > 3000:
        await message.answer("Ответьте текстом до 3000 символов или отправьте геопозицию")
        return
    notice = "Не удалось передать ответ. Попробуйте ещё раз"
    try:
        response = await api.post(
            f"/api/v1/escalations/{case_id}/message",
            json={"sender": "customer", "chat_id": message.chat.id, "text": text},
            headers={"Authorization": f"Bearer {bot.token}"},
        )
        if response.is_success:
            notice = "Ответ передан оператору"
        elif response.status_code in {404, 409}:
            notice = "Ответ по этому уточнению сейчас недоступен"
    except httpx.RequestError:
        pass
    await message.answer(notice)


@router.message(Application.active, F.chat.type == "private")
async def answer(message: Message, state: FSMContext, api: httpx.AsyncClient) -> None:
    data = await state.get_data()
    if data["screen"] == "text_input":
        text = (message.text or "").strip()
        if not text:
            await message.answer(TEXT_PROMPT)
            return
        await state.update_data(draft={"raw_text": text}, submission_started=True)
        await parse_text(message, state, api)
        return
    if data["screen"] != "question":
        await message.answer("Используйте кнопки в последнем сообщении от бота")
        return
    field = data["field"]
    if field in POINTS:
        if message.location is None:
            await message.answer(FIELDS[field][1])
            return
        value = (message.location.latitude, message.location.longitude)
    elif field in {"service_type", *FLAGS}:
        await message.answer("Используйте кнопки в последнем сообщении от бота")
        return
    else:
        value = (message.text or "").strip()
        if not value:
            await message.answer("Отправьте ответ текстом")
            return
        if field in ADDRESS_POINTS and len(value) > 100:
            await message.answer("Укажите адрес длиной до 100 символов")
            return
    await save_answer(message, state, field, value)


async def main() -> None:
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        log.error("Укажите TELEGRAM_CLIENT_BOT_TOKEN в .env для запуска клиентского бота через Compose")
        return
    api_base = os.environ.get("API_BASE", "http://app:8000").rstrip("/")
    dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
    dispatcher.include_router(router)
    async with httpx.AsyncClient(base_url=api_base, timeout=65) as api:
        await dispatcher.start_polling(Bot(token=token), api=api)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())

