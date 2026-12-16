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
        TELEGRAM_BOT_TOKEN=SimpleNamespace(get_secret_value=lambda: "test-token"),
        TELEGRAM_NOTIFICATION_TIMEOUT_SECONDS=5.0,
    )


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
            f"acc:{offer.assignment_id}:{offer.attempt_id}",
        )
        self.assertEqual(
            reject["callback_data"],
            f"rej:{offer.assignment_id}:{offer.attempt_id}",
        )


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

    async def test_deliver_offer_never_raises(self):
        with patch.object(
            telegram_notify, "send_message", AsyncMock(side_effect=RuntimeError("boom"))
        ):
            await telegram_notify._deliver_offer("token", 42, make_offer(), 5.0)


class SendOfferChannelTest(IsolatedAsyncioTestCase):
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
        result.scalars = Mock(return_value=Mock(all=Mock(return_value=[])))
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
