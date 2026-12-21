"""Телеграм-мост модуля 5: доставка офферов и привязка исполнителей."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from _isolated_settings import isolated_settings

T0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)

with isolated_settings():
    from models.contractor import Contractor
    from schemas.selection_contracts import OfferNotification
    from services import module5_client, telegram_notify
    from services.contractor_binding import (
        ContractorBindingError,
        bind_chat,
        set_availability,
    )
    from services.module5_client import Module5ClientImpl


def settings_with_token():
    return SimpleNamespace(
        TELEGRAM_CONTRACTOR_BOT_TOKEN=SimpleNamespace(get_secret_value=lambda: "test-token"),
        TELEGRAM_OPERATOR_BOT_TOKEN=SimpleNamespace(get_secret_value=lambda: "op-token"),
        TELEGRAM_CLIENT_BOT_TOKEN=None,
        TELEGRAM_OPERATOR_CHAT_IDS=[7],
        TELEGRAM_NOTIFICATION_TIMEOUT_SECONDS=5.0,
    )


def settings_with_client_token():
    settings = settings_with_token()
    settings.TELEGRAM_CLIENT_BOT_TOKEN = SimpleNamespace(
        get_secret_value=lambda: "client-token"
    )
    return settings


def make_offer(**overrides):
    values = {
        "assignment_id": uuid.uuid4(),
        "attempt_id": uuid.uuid4(),
        "request_id": uuid.uuid4(),
        "contractor_id": "contractor-1",
        "company_name": "Тестовый эвакуатор",
        "attempt_order": 1,
        "city": "Санкт-Петербург",
        "location_address": "Невский пр., 1",
        "destination_address": "Лиговский пр., 10",
        "vehicle_category": "sedan",
        "eta_to_pickup_seconds": 900,
        "expires_at": T0 + timedelta(seconds=60),
    }
    return OfferNotification(**{**values, **overrides})


class OfferMessageFormatTest(IsolatedAsyncioTestCase):
    async def test_includes_all_fields_and_price(self):
        text = telegram_notify.format_offer_message(make_offer(estimated_price=3500.0))
        self.assertIn("Санкт-Петербург", text)
        self.assertIn("Невский пр., 1", text)
        self.assertIn("Лиговский пр., 10", text)
        self.assertIn("sedan", text)
        self.assertIn("15 мин", text)
        self.assertIn("3500 ₽", text)

    async def test_omits_price_and_eta_when_none(self):
        offer = make_offer(estimated_price=None, eta_to_pickup_seconds=None)
        text = telegram_notify.format_offer_message(offer)
        self.assertNotIn("₽", text)
        self.assertIn("уточняется", text)

    async def test_keyboard_callback_format_fixed(self):
        offer = make_offer()
        keyboard = telegram_notify.offer_keyboard(offer)
        buttons = keyboard["inline_keyboard"][0]
        accept, reject = buttons[0], buttons[1]
        self.assertEqual(
            accept["callback_data"],
            f"acc:{offer.attempt_id}",
        )
        self.assertEqual(
            reject["callback_data"],
            f"rej:{offer.attempt_id}",
        )
        for button in buttons:
            self.assertLessEqual(len(button["callback_data"].encode()), 64)


class SendMessageTest(IsolatedAsyncioTestCase):
    async def test_returns_true_on_success(self):
        response = AsyncMock(status_code=200)
        with patch.object(telegram_notify.httpx, "AsyncClient") as client_cls:
            client_cls.return_value.__aenter__ = AsyncMock(return_value=client_cls.return_value)
            client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            client_cls.return_value.post = AsyncMock(return_value=response)
            ok = await telegram_notify.send_message("token", 42, "hello")
        self.assertTrue(ok)

    async def test_returns_false_on_http_error(self):
        response = AsyncMock(status_code=400, text="bad request")
        with patch.object(telegram_notify.httpx, "AsyncClient") as client_cls:
            client_cls.return_value.__aenter__ = AsyncMock(return_value=client_cls.return_value)
            client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            client_cls.return_value.post = AsyncMock(return_value=response)
            ok = await telegram_notify.send_message("token", 42, "hello")
        self.assertFalse(ok)

    async def test_returns_false_on_network_error(self):
        with patch.object(telegram_notify.httpx, "AsyncClient") as client_cls:
            client_cls.return_value.__aenter__ = AsyncMock(return_value=client_cls.return_value)
            client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            client_cls.return_value.post = AsyncMock(side_effect=ConnectionError("no network"))
            ok = await telegram_notify.send_message("token", 42, "hello")
        self.assertFalse(ok)

    async def test_deliver_never_raises(self):
        with patch.object(
            telegram_notify, "send_message", AsyncMock(side_effect=RuntimeError("boom"))
        ):
            await telegram_notify._deliver("token", 42, "text", None, 5.0, "тест")


class SendOfferChannelTest(IsolatedAsyncioTestCase):
    async def test_empty_token_disables_delivery(self):
        config = settings_with_token()
        config.TELEGRAM_CONTRACTOR_BOT_TOKEN = SimpleNamespace(get_secret_value=lambda: "")
        with patch.object(module5_client, "settings", config), patch.object(
            module5_client, "_resolve_contractor_chat",
        ) as lookup:
            result = await Module5ClientImpl().send_offer(AsyncMock(), make_offer())
        lookup.assert_not_called()
        self.assertEqual(result.channel, "log")

    async def test_falls_back_to_log_without_token(self):
        result = await Module5ClientImpl().send_offer(AsyncMock(), make_offer())
        self.assertTrue(result.delivered)
        self.assertEqual(result.channel, "log")

    async def test_falls_back_to_log_without_bound_chat(self):
        with (
            patch.object(module5_client, "settings", settings_with_token()),
            patch.object(module5_client, "_resolve_contractor_chat", AsyncMock(return_value=None)),
        ):
            result = await Module5ClientImpl().send_offer(AsyncMock(), make_offer())
        self.assertEqual(result.channel, "log")

    async def test_uses_telegram_when_chat_bound(self):
        with (
            patch.object(module5_client, "settings", settings_with_token()),
            patch.object(module5_client, "_resolve_contractor_chat", AsyncMock(return_value=42)),
            patch.object(telegram_notify, "schedule_offer") as schedule,
        ):
            result = await Module5ClientImpl().send_offer(AsyncMock(), make_offer())
        self.assertEqual(result.channel, "telegram")
        self.assertEqual(schedule.call_args.args[:2], ("test-token", 42))

    async def test_chat_lookup_failure_falls_back_to_log(self):
        db = AsyncMock()
        db.execute = AsyncMock(side_effect=RuntimeError("db down"))
        with patch.object(module5_client, "settings", settings_with_token()):
            result = await Module5ClientImpl().send_offer(db, make_offer())
        self.assertEqual(result.channel, "log")


def make_case(**overrides):
    values = {
        "id": uuid.uuid4(),
        "request_id": uuid.uuid4(),
        "stage": SimpleNamespace(value="assignment"),
        "violation_reason": SimpleNamespace(value="candidates_exhausted"),
        "deadline": T0,
        "details": {"attempts_made": 3, "source_reason": "all_candidates_exhausted"},
    }
    return SimpleNamespace(**{**values, **overrides})


class OperatorPushTest(IsolatedAsyncioTestCase):
    async def test_skipped_without_token(self):
        with patch.object(telegram_notify, "schedule_operator_messages") as schedule:
            await module5_client.push_operator_case(AsyncMock(), make_case())
        schedule.assert_not_called()

    async def test_pushes_with_context(self):
        case = make_case()
        context = {"city": "Санкт-Петербург", "client_phone": "+79990000000"}
        with (
            patch.object(module5_client, "settings", settings_with_token()),
            patch.object(module5_client, "collect_request_context", AsyncMock(return_value=context)),
            patch.object(telegram_notify, "schedule_operator_messages") as schedule,
        ):
            await module5_client.push_operator_case(AsyncMock(), case)
        schedule.assert_called_once()
        token, chat_ids, text = schedule.call_args.args[:3]
        self.assertEqual(token, "op-token")
        self.assertEqual(chat_ids, [7])
        self.assertIn("Санкт-Петербург", text)
        keyboard = schedule.call_args.kwargs["reply_markup"]
        callbacks = [b["callback_data"] for b in keyboard["inline_keyboard"][0]]
        self.assertIn(f"req:{case.request_id}", callbacks)
        self.assertIn(f"res:{case.id}", callbacks)
        self.assertNotIn(f"fill:{case.id}", callbacks)

    async def test_clarification_case_has_same_keyboard(self):
        case = make_case(violation_reason=SimpleNamespace(value="needs_clarification"))
        with (
            patch.object(module5_client, "settings", settings_with_token()),
            patch.object(module5_client, "collect_request_context", AsyncMock(return_value={})),
            patch.object(telegram_notify, "schedule_operator_messages") as schedule,
        ):
            await module5_client.push_operator_case(AsyncMock(), case)
        keyboard = schedule.call_args.kwargs["reply_markup"]
        callbacks = [b["callback_data"] for b in keyboard["inline_keyboard"][0]]
        self.assertIn(f"req:{case.request_id}", callbacks)
        self.assertIn(f"res:{case.id}", callbacks)
        self.assertNotIn(f"fill:{case.id}", callbacks)

    async def test_context_failure_still_pushes(self):
        with (
            patch.object(module5_client, "settings", settings_with_token()),
            patch.object(
                module5_client,
                "collect_request_context",
                AsyncMock(side_effect=RuntimeError("db down")),
            ),
            patch.object(telegram_notify, "schedule_operator_messages") as schedule,
        ):
            await module5_client.push_operator_case(AsyncMock(), make_case())
        schedule.assert_called_once()

    async def test_skipped_without_operator_chats(self):
        settings = settings_with_token()
        settings.TELEGRAM_OPERATOR_CHAT_IDS = []
        with (
            patch.object(module5_client, "settings", settings),
            patch.object(telegram_notify, "schedule_operator_messages") as schedule,
        ):
            await module5_client.push_operator_case(AsyncMock(), make_case())
        schedule.assert_not_called()


class OperatorMessageFormatTest(IsolatedAsyncioTestCase):
    async def test_format(self):
        text = telegram_notify.format_operator_message(
            case_id="case-1",
            request_id="req-1",
            stage="assignment",
            reason="window_expired",
            deadline=T0,
            attempts_made=2,
            source_reason="window_timeout",
        )
        self.assertIn("case-1", text)
        self.assertIn("req-1", text)
        self.assertIn("window_expired", text)
        self.assertIn("2", text)
        self.assertIn("window_timeout", text)

    async def test_format_with_context(self):
        text = telegram_notify.format_operator_message(
            case_id="case-1",
            request_id="req-1",
            stage="execution",
            reason="execution_overdue",
            context={
                "city": "Санкт-Петербург",
                "location_address": "Невский, 1",
                "destination_address": "Лиговский, 10",
                "vehicle": "Kia Rio sedan",
                "client_name": "Иван",
                "client_phone": "+79990000000",
                "contractor_name": "Эвакуатор №1",
                "contractor_phone": "+79991112233",
                "assigned_price": 3500.0,
            },
        )
        self.assertIn("Санкт-Петербург", text)
        self.assertIn("Невский, 1", text)
        self.assertIn("Kia Rio sedan", text)
        self.assertIn("Эвакуатор №1", text)
        self.assertIn("+79991112233", text)
        self.assertIn("3500 ₽", text)

    async def test_format_omits_empty_context(self):
        text = telegram_notify.format_operator_message(
            case_id="case-1",
            request_id="req-1",
            stage="assignment",
            reason="no_eligible_contractors",
            context={"city": None, "vehicle": ""},
        )
        self.assertNotIn("Маршрут:", text)
        self.assertNotIn("Авто:", text)


def make_contractor(**overrides):
    values = {
        "id": "contractor-1",
        "name": "Тестовый эвакуатор",
        "contact_phone": "+79990001122",
        "telegram_chat_id": None,
    }
    return Contractor(**{**values, **overrides})


def db_returning(*entities):
    """Заглушка сессии: db.execute(...) возвращает сущности по одной за вызов."""
    queue = list(entities)
    db = AsyncMock()

    async def execute(*args, **kwargs):
        entity = queue.pop(0) if queue else None
        result = Mock()
        result.scalar_one_or_none = Mock(return_value=entity)
        result.scalars = Mock(return_value=Mock(all=Mock(return_value=[entity] if entity else [])))
        return result

    db.execute = execute
    return db


class BindChatTest(IsolatedAsyncioTestCase):
    async def test_requires_identifier(self):
        with self.assertRaises(ContractorBindingError) as ctx:
            await bind_chat(db_returning(), 42)
        self.assertEqual(ctx.exception.code, "contractor_identifier_required")

    async def test_not_found_by_id(self):
        db = db_returning(None)
        with self.assertRaises(ContractorBindingError) as ctx:
            await bind_chat(db, 42, contractor_id="missing")
        self.assertEqual(ctx.exception.code, "contractor_not_found")

    async def test_binds_by_phone(self):
        contractor = make_contractor()
        # первый запрос — поиск по телефону, второй — проверка занятости чата
        db = db_returning(contractor, None)
        result = await bind_chat(db, 42, phone="+79990001122")
        self.assertEqual(result.telegram_chat_id, 42)

    async def test_rejects_chat_bound_to_other(self):
        contractor = make_contractor(id="contractor-2")
        owner = make_contractor(id="contractor-1", telegram_chat_id=42)
        db = db_returning(contractor, owner)
        with self.assertRaises(ContractorBindingError) as ctx:
            await bind_chat(db, 42, contractor_id="contractor-2")
        self.assertEqual(ctx.exception.code, "chat_already_bound")


class AvailabilityTest(IsolatedAsyncioTestCase):
    async def test_toggles_by_chat(self):
        contractor = make_contractor(telegram_chat_id=42, is_available=True)
        db = db_returning(contractor)
        result = await set_availability(db, 42, False)
        self.assertFalse(result.is_available)

    async def test_unbound_chat_rejected(self):
        db = db_returning(None)
        with self.assertRaises(ContractorBindingError) as ctx:
            await set_availability(db, 42, True)
        self.assertEqual(ctx.exception.code, "contractor_not_bound")


def make_assigned_event(**overrides):
    values = {
        "request_id": uuid.uuid4(),
        "contractor_id": "contractor-1",
        "estimated_arrival_minutes": 25,
        "estimated_price": 3500.0,
        "assigned_at": T0,
    }
    return SimpleNamespace(**{**values, **overrides})


def customer_db(chat_id=908522149, contractor_name="Эвакуатор №1"):
    """Сессия с привязанным чатом заказчика и именем подрядчика."""
    db = db_returning(chat_id)
    db.get = AsyncMock(return_value=SimpleNamespace(name=contractor_name))
    return db


class CustomerPushTest(IsolatedAsyncioTestCase):
    async def test_assigned_push_includes_contractor_eta_price(self):
        event = make_assigned_event()
        db = customer_db()
        with (
            patch.object(module5_client, "settings", settings_with_client_token()),
            patch.object(telegram_notify, "schedule_message") as schedule,
        ):
            await module5_client.push_customer_assigned(db, event)
        schedule.assert_called_once()
        token, chat_id, text = schedule.call_args.args[:3]
        self.assertEqual(token, "client-token")
        self.assertEqual(chat_id, 908522149)
        self.assertIn("Эвакуатор №1", text)
        self.assertIn("25 мин", text)
        self.assertIn("3500 ₽", text)
        self.assertIn(str(event.request_id)[:8], text)

    async def test_assigned_push_without_eta_and_price_still_sent(self):
        event = make_assigned_event(estimated_arrival_minutes=None, estimated_price=None)
        db = customer_db()
        with (
            patch.object(module5_client, "settings", settings_with_client_token()),
            patch.object(telegram_notify, "schedule_message") as schedule,
        ):
            await module5_client.push_customer_assigned(db, event)
        schedule.assert_called_once()
        text = schedule.call_args.args[2]
        self.assertIn("назначен исполнитель", text)
        self.assertNotIn("мин.", text)
        self.assertNotIn("₽", text)

    async def test_notify_assigned_pushes_even_without_eta(self):
        event = make_assigned_event(estimated_arrival_minutes=None)
        db = customer_db()
        with (
            patch.object(module5_client, "settings", settings_with_client_token()),
            patch.object(telegram_notify, "schedule_message") as schedule,
        ):
            await Module5ClientImpl().notify_assigned(db, event)
        schedule.assert_called_once()
        self.assertIn("Исполнитель найден", schedule.call_args.args[2])

    async def test_escalation_push_has_readable_reason(self):
        case = make_case(
            violation_reason=SimpleNamespace(value="no_eligible_contractors")
        )
        with (
            patch.object(module5_client, "settings", settings_with_client_token()),
            patch.object(telegram_notify, "schedule_message") as schedule,
        ):
            await module5_client.push_customer_escalated(customer_db(), case)
        schedule.assert_called_once()
        self.assertEqual(schedule.call_args.args[1], 908522149)
        text = schedule.call_args.args[2]
        self.assertIn("передана оператору", text)
        self.assertIn("не найдены подходящие исполнители", text)

    async def test_completed_push(self):
        request_id = uuid.uuid4()
        db = db_returning(908522149)
        with (
            patch.object(module5_client, "settings", settings_with_client_token()),
            patch.object(telegram_notify, "schedule_message") as schedule,
        ):
            await module5_client.push_customer_completed(db, request_id)
        schedule.assert_called_once()
        text = schedule.call_args.args[2]
        self.assertIn("Заказ завершён", text)
        self.assertIn(str(request_id)[:8], text)

    async def test_skipped_without_client_token(self):
        with patch.object(telegram_notify, "schedule_message") as schedule:
            await module5_client.push_customer_assigned(
                customer_db(), make_assigned_event()
            )
        schedule.assert_not_called()

    async def test_skipped_without_bound_chat(self):
        db = db_returning(None)
        with (
            patch.object(module5_client, "settings", settings_with_client_token()),
            patch.object(telegram_notify, "schedule_message") as schedule,
        ):
            await module5_client.push_customer_completed(db, uuid.uuid4())
        schedule.assert_not_called()

    async def test_operator_case_also_pushes_customer(self):
        case = make_case(
            violation_reason=SimpleNamespace(value="execution_overdue")
        )
        with (
            patch.object(module5_client, "settings", settings_with_client_token()),
            patch.object(module5_client, "collect_request_context", AsyncMock(return_value={})),
            patch.object(telegram_notify, "schedule_message") as schedule,
            patch.object(telegram_notify, "schedule_operator_messages"),
        ):
            await module5_client.push_operator_case(customer_db(), case)
        # два пуша: оператору (schedule_operator_messages, замокан) и заказчику
        schedule.assert_called_once()
        self.assertEqual(schedule.call_args.args[1], 908522149)
        self.assertIn("передана оператору", schedule.call_args.args[2])
