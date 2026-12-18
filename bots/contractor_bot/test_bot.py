"""Проверка маршрутизации aiogram без Telegram, сети и настоящих токенов."""

import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from aiogram import Bot, Dispatcher
from aiogram.types import Update

from . import main
from .api import ContractorAPI


class ContractorBotTest(IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.dispatcher = Dispatcher()
        cls.dispatcher.include_router(main.router)

    async def asyncSetUp(self):
        self.sender = {"id": 123, "is_bot": False, "first_name": "Иван"}
        self.message = {
            "message_id": 1, "date": 1700000000, "from": self.sender,
            "chat": {"id": 123, "type": "private"}, "text": "Заказ",
        }
        self.bot = Bot("123:dummy")
        self.addAsyncCleanup(self.bot.session.close)
        self.telegram = self.enterContext(patch.object(self.bot.session, "make_request", AsyncMock()))
        self.http = AsyncMock()
        client = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="http://test", transport=httpx.MockTransport(self.http),
        ))
        self.api = ContractorAPI(client)
        self.job = {
            "contractor_name": "Парк",
            "assignment_id": str(uuid4()), "request_id": str(uuid4()), "city": "Москва",
            "location_address": "Улица А", "destination_address": "Улица Б", "vehicle_category": "sedan",
        }
        self.offer = {
            **self.job, "attempt_id": str(uuid4()), "expires_at": "2027-01-01T10:00:00Z",
            "estimated_price": 1500, "eta_to_pickup_seconds": 600,
        }
        self.state = {"name": "Парк", "is_available": True, "offers": [], "active_assignments": []}

    async def feed(self, command=None, callback=None, sender=None, **extra):
        self.telegram.reset_mock()
        if callback:
            body = {"callback_query": {
                "id": "1", "from": sender or self.sender, "message": self.message,
                "chat_instance": "chat", "data": callback,
            }}
        else:
            body = {"message": {**self.message, "text": command, **extra}}
        update = Update.model_validate({"update_id": 1, **body})
        await self.dispatcher.feed_update(self.bot, update, api=self.api)
        return self.telegram.await_args.args[1]

    async def test_unbound_start_and_own_contact(self):
        self.http.side_effect = [
            httpx.Response(404, json={"detail": "contractor_not_bound"}),
            httpx.Response(200, json={"name": "Парк"}),
        ]
        start = await self.feed("/start")
        self.assertTrue(start.reply_markup.keyboard[0][0].request_contact)
        contact = {"phone_number": "70000000000", "first_name": "Иван"}
        await self.feed(contact={**contact, "user_id": 999})
        self.assertEqual(self.http.await_count, 1)
        result = await self.feed(contact={**contact, "user_id": 123})
        self.assertIn("Парк", result.text)
        self.assertEqual(json.loads(self.http.await_args.args[0].content), {
            "phone": "70000000000", "telegram_chat_id": 123,
        })

    async def test_shared_chat_starts_without_manual_binding(self):
        self.http.return_value = httpx.Response(200, json={
            **self.state, "name": "Исполнителей в чате: 30", "contractor_count": 30, "available_count": 23,
        })
        result = await self.feed("/start")
        self.assertIn("На линии: 23", result.text)
        self.assertEqual(result.reply_markup, main.MENU)
        self.assertEqual(self.http.await_args.args[0].method, "GET")

    async def test_shift(self):
        for command, available in ((main.ON, True), (main.OFF, False)):
            self.http.return_value = httpx.Response(200, json={**self.state, "is_available": available})
            await self.feed(command)
            req = self.http.await_args.args[0]
            self.assertEqual(req.url.path, "/api/v1/contractors/availability")
            self.assertEqual(json.loads(req.content), {"telegram_chat_id": 123, "is_available": available})

    async def test_restore_accept_and_finish(self):
        offered = httpx.Response(200, json={**self.state, "offers": [self.offer]})
        assigned = httpx.Response(200, json={**self.state, "active_assignments": [self.job]})
        self.http.side_effect = [
            offered, offered, httpx.Response(200, json={"id": self.job["assignment_id"]}),
            assigned, assigned, httpx.Response(200, json={}),
        ]
        offer = await self.feed("/active")
        self.assertIn("Исполнитель: Парк", offer.text)
        self.assertIn("1500 ₽", offer.text)
        button = offer.reply_markup.inline_keyboard[0][0]
        self.assertEqual(button.callback_data, "acc:" + self.offer["attempt_id"])
        accepted = await self.feed(callback=button.callback_data)
        self.assertIn("Заказ принят", accepted.text)
        restored = await self.feed(main.ACTIVE)
        self.assertEqual(accepted.reply_markup, restored.reply_markup)
        finish = restored.reply_markup.inline_keyboard[0][0].callback_data
        confirm = await self.feed(callback=finish)
        done, back = confirm.reply_markup.inline_keyboard[0]
        self.assertEqual((await self.feed(callback=back.callback_data)).reply_markup, restored.reply_markup)
        await self.feed(callback=finish)
        self.assertEqual(self.http.await_count, 4)
        result = await self.feed(callback=done.callback_data)
        self.assertIn("завершён", result.text)
        self.assertIsNone(result.reply_markup)
        self.assertEqual(self.http.await_args.args[0].url.path, f"/api/v1/requests/{self.job['request_id']}/complete")

    async def test_reject_and_repeated_click(self):
        self.http.side_effect = [
            httpx.Response(200, json={**self.state, "offers": [self.offer]}),
            httpx.Response(200, json={}),
            httpx.Response(200, json=self.state),
        ]
        data = "rej:" + self.offer["attempt_id"]
        result = await self.feed(callback=data)
        self.assertIsNone(result.reply_markup)
        self.assertTrue(self.http.await_args.args[0].url.path.endswith("/reject"))
        repeated = await self.feed(callback=data)
        self.assertTrue(repeated.show_alert)
        self.assertEqual(self.http.await_count, 3)

    async def test_foreign_or_invalid_actions_never_post(self):
        data = "acc:" + self.offer["attempt_id"]
        await self.feed(callback=data, sender={**self.sender, "id": 999})
        await self.feed(callback="acc:bad")
        self.http.assert_not_awaited()
        self.http.return_value = httpx.Response(200, json=self.state)
        for callback in (data, "rej:" + self.offer["attempt_id"], "done:" + self.job["assignment_id"]):
            self.assertTrue((await self.feed(callback=callback)).show_alert)
            req = self.http.await_args.args[0]
            self.assertEqual(req.method, "GET")
            self.assertEqual(req.url.params["telegram_chat_id"], "123")

    async def test_expired_during_click_and_network_error(self):
        self.http.side_effect = [
            httpx.Response(200, json={**self.state, "offers": [self.offer]}),
            httpx.Response(409, json={"detail": "attempt_expired"}),
            httpx.ReadTimeout("timeout"),
            httpx.Response(503, text="internal details"),
        ]
        expired = await self.feed(callback="acc:" + self.offer["attempt_id"])
        self.assertIn("истекло", expired.text)
        for _ in range(2):
            self.assertIn("Нет ответа", (await self.feed("/active")).text)
