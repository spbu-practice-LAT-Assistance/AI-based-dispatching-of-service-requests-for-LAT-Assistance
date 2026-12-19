"""Text intake, simulated provider responses and the customer bot's REST contract."""

import uuid
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch

import httpx

import test_request_processing as fixtures
from nlp_config import NLPSettings
from services.mock_nlp import extract_locally
from services.nlp import NLPDiagnostic, NLPInvalidResult
from services.nlp_factory import create_nlp_adapter
from services.request_dispatch import DispatchCode, DispatchError, RequestDispatchService
from services.request_extraction import extract_request_nlp
from test_evaluation_external import SimulatedTransport, fake_settings
from test_module1_validation_regressions import fact
from test_request_dispatch import ROUTE_GEOMETRY
from test_request_parse import API, ready_fields

SPB = "Санкт-Петербург"
A = "В Санкт-Петербурге нужен эвакуатор. Toyota Camry. Колёса свободны, подъехать можно"
B = "Нужен эвакуатор в СПб, легковой автомобиль, колёса не заблокированы, препятствий для подъезда нет"
CLEAR = {"wheels_locked": False, "access_restricted": False}
NOTE = "Подъехать можно. Колёса не заблокированы"


class TextFactsTest(IsolatedAsyncioTestCase):
    def test_city_forms_and_context(self):
        for text, city in (
            (A, SPB), ("Нужен эвакуатор в Петербурге", SPB), ("Эвакуация в СПб", SPB),
            ("Машина сломалась в Питере", SPB), ("Город Санкт-Петербург", SPB),
            ("Нужна эвакуация по Санкт-Петербургу", SPB), ("Нужна помощь в Москве", "Москва"),
            ("Автомобиль находится в Москве", "Москва"), ("Эвакуатор в Казани", "Казань"),
            ("Автомобиль находится в городе Екатеринбурге", "Екатеринбург"),
            ("В Нижнем Новгороде", "Нижний Новгород"), ("в Ростове-на-Дону", "Ростов-на-Дону"),
            ("В Тюмени", "Тюмень"), ("В Ростове на Дону", "Ростов-на-Дону"), ("В Санкт‑Петербурге", SPB), ("Москва или Казань", None),
            ("Вчера ездил в Москву", None), ("Отвезти в Москву", None), ("Не в Казани", None),
            ("Питерская улица", None), ("Нужен эвакуатор", None),
        ):
            with self.subTest(text=text):
                result = extract_locally(text, 1)
                self.assertEqual(result.fields.city, city)
                if city:
                    self.assertIn(result.evidence["city"], text)

    async def test_unlisted_alternative_is_not_a_confirmed_choice(self):
        text = "То Тверь, то Торжок. Привезут либо седан, либо грузовик."
        for result in (extract_locally(text, 1), await self.simulate(text, {
            "city": fact("Тверь", "Тверь"), "vehicle_category": fact("truck", "грузовик"),
        })):
            self.assertIsNone(result.fields.city)
            self.assertIsNone(result.fields.vehicle_category)
            self.assertFalse(result.evidence)

    def test_three_states(self):
        for name, value, examples in (
            ("wheels_locked", False, [
                "Колёса свободны", "Колеса свободные", "Колёса не заблокированы", "Блокировки колёс нет",
                "Все колёса свободно крутятся", "Колёса вращаются свободно", "Колёса не заклинило",
                "Ни одно колесо не заблокировано", "КОЛЕСА НЕ ЗАБЛОКИРОВАНЫ, но одно колесо повреждено",
            ]),
            ("wheels_locked", True, [
                "Колёса заблокированы", "Колёса не крутятся", "Одно колесо заклинило",
                "Передние колёса заблокированы", "Машина на заблокированных колёсах",
            ]),
            ("access_restricted", False, [
                "Подъехать можно", "Подъезд свободен", "Эвакуатор сможет подъехать",
                "Препятствий для подъезда нет", "Подъезд не затруднён", "Подьехать можно",
            ]),
            ("access_restricted", True, [
                "Подъезд затруднён", "Подъехать невозможно", "Проезд перекрыт",
                "Машина находится в подземном паркинге с ограниченной высотой",
            ]),
            ("wheels_locked", None, [
                "Колёса вроде свободны", "Не знаю, заблокированы ли колёса", "Не едет",
                "Автомобиль не заводится", "Возможно, колесо заклинило", "Если колёса заблокированы",
                "Колёса свободны, но одно колесо заклинило", "Колёса свободны?", "Не все колёса свободны", "Передние колёса свободны",
            ]),
            ("access_restricted", None, [
                "Подъехать, наверное, можно", "Проезд перекрыт, подъехать можно", "Подъехать можно?",
            ]),
        ):
            for text in examples:
                with self.subTest(text=text):
                    result = extract_locally(text, 1)
                    self.assertIs(getattr(result.fields.execution_conditions, name, None), value)
                    if value is not None:
                        self.assertIn(result.evidence[f"execution_conditions.{name}"], text)

    async def simulate(self, text, fields):
        transport = SimulatedTransport([text], [fields])
        with patch("services.request_extraction.create_nlp_adapter",
                   lambda settings: create_nlp_adapter(settings, transport=transport)):
            return await extract_request_nlp(text, revision=3, settings=fake_settings())

    def test_explicit_equipment_is_not_inferred_from_locking(self):
        for text, expected in (
            ("Подкатные тележки согласованы", ["wheel_dollies"]),
            ("Нужны подкатные тележки", ["wheel_dollies"]),
            ("Колёса заблокированы", None),
            ("Не нужны подкатные тележки", None),
            ("Специальных требований нет", []),
        ):
            with self.subTest(text=text):
                self.assertEqual(extract_locally(text, 1).fields.equipment_requirements, expected)

    async def test_gigachat_omissions_and_details(self):
        text = f"В Петербурге нужен эвакуатор. {NOTE}"
        for fields in ({}, {"execution_conditions": {"details": fact(NOTE, NOTE)}}, {
            "city": fact("в Петербурге", "В Петербурге"),
            "execution_conditions": {"wheels_locked": fact(False, "Колёса не заблокированы"),
                                     "details": fact(NOTE, NOTE)},
        }):
            with self.subTest(fields=fields):
                result = await self.simulate(text, fields)
                self.assertEqual(result.fields.city, SPB)
                self.assertIs(result.fields.execution_conditions.wheels_locked, False)
                self.assertIs(result.fields.execution_conditions.access_restricted, False)
                self.assertEqual(result.input_revision, 3)
                for quote in result.evidence.values():
                    self.assertIn(quote, text)

    async def test_gigachat_unconfirmed_or_competing_claims(self):
        for text, fields in (
            ("Машина не едет", {"city": fact("Москва", "Машина"), "execution_conditions": {
                "wheels_locked": fact(True, "не едет"), "access_restricted": fact(True, "не едет")}}),
            ("Москва или Казань", {"city": fact("Москва", "Москва")}),
            ("Колёса свободны, одно колесо заклинило", {
                "execution_conditions": {"wheels_locked": fact(False, "Колёса свободны")}}),
            ("Не знаю, заблокированы ли колёса", {
                "execution_conditions": {"wheels_locked": fact(False, "заблокированы ли колёса")}}),
            ("Машина не едет", {"equipment_requirements": fact(["wheel_dollies"], "не едет")}),
        ):
            with self.subTest(text=text):
                result = await self.simulate(text, fields)
                self.assertFalse(result.fields.model_dump(exclude_none=True))
                self.assertFalse(result.evidence)

    async def test_note_and_wrong_flag_from_same_quote(self):
        quote = "Ни одно колесо не заблокировано"
        result = await self.simulate(quote, {"execution_conditions": {
            "details": fact(quote, quote), "access_restricted": fact(False, quote),
        }})
        conditions = result.fields.execution_conditions
        self.assertIs(conditions.wheels_locked, False)
        self.assertIsNone(conditions.access_restricted)
        self.assertEqual(conditions.details, quote)
        self.assertNotIn("execution_conditions.access_restricted", result.evidence)

    async def test_bad_json_is_not_replaced_by_local_results(self):
        class Malformed(SimulatedTransport):
            async def respond(self, request):
                if request.url.path.endswith("/oauth"):
                    return await super().respond(request)
                return httpx.Response(200, json={"choices": [{
                    "finish_reason": "stop", "message": {"role": "assistant", "content": "{"},
                }]})

        with patch("services.request_extraction.create_nlp_adapter",
                   lambda settings: create_nlp_adapter(settings, transport=Malformed([A]))):
            with self.assertRaises(NLPInvalidResult) as error:
                await extract_request_nlp(A, revision=1, settings=fake_settings())
        self.assertEqual(error.exception.diagnostic, NLPDiagnostic.INVALID_JSON)


@skipUnless(fixtures.DATABASE_URL, "Requires isolated PostgreSQL")
class TextIntakePostgresTest(fixtures.RequestProcessingPostgresFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch.object(fixtures.database, "async_session", self.sessions))
        self.enterContext(patch("routers.requests.settings", NLPSettings(_env_file=None, NLP_PROVIDER="mock")))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fixtures.app), base_url="http://synthetic",
        ))

    async def register(self, **payload):
        response = await self.client.post(API, json={
            **payload, "source_channel": "chat", "telegram_chat_id": 12345, "external_id": f"client-bot:{uuid.uuid4()}",
        })
        return uuid.UUID(response.raise_for_status().json()["id"])

    async def parse(self, key):
        response = await self.client.post(f"{API}/{key}/parse")
        data = response.raise_for_status().json()
        saved = (await self.client.get(f"{API}/{key}")).raise_for_status().json()
        for field in ("city", "execution_conditions", "missing_fields", "blocking_reasons", "validated_revision"):
            self.assertEqual(data[field], saved[field])
        self.assertNotIn("evidence", data["parsed_data"] or {})
        return data

    async def update(self, key, revision, **values):
        response = await self.client.patch(f"{API}/{key}", json={"expected_revision": revision, **values})
        return response.raise_for_status().json()

    async def test_chat_text_and_geometry(self):
        for text in (A, B):
            with self.subTest(text=text):
                key = await self.register(raw_text=text)
                data = await self.parse(key)
                self.assertEqual((data["service_type"], data["city"]), ("towing", SPB))
                self.assertEqual(data["execution_conditions"], {**CLEAR, "details": None})
                missing = ["destination_location", "pickup_location"]
                self.assertEqual(data["missing_fields"], missing + (["vehicle_category"] if text == A else []))
                await self.update(key, 1, vehicle_category="passenger_car", location_address="Макет Альфа",
                                  destination_address="Макет Бета", execution_conditions={"details": NOTE},
                                  **ROUTE_GEOMETRY)
                for _ in range(2):
                    data = await self.parse(key)
                    self.assertEqual((data["status"], data["missing_fields"], data["blocking_reasons"]),
                                     ("parsed", [], []))
                row, _ = await self.snapshot(key)
                for path in ("city", "execution_conditions.wheels_locked", "execution_conditions.access_restricted"):
                    self.assertEqual(row["field_sources"][path], {"revision": 2, "source": "nlp", "evidence_path": path})
                    self.assertIn(row["parsed_data"]["nlp_result"]["evidence"][path], text)
                snapshot = await RequestDispatchService(self.sessions).claim_dispatch(key)
                self.assertEqual((snapshot.city, snapshot.validated_revision, snapshot.revision), (SPB, 2, 2))
                self.assertEqual(snapshot.execution_conditions.details, NOTE)
                self.assertIs(snapshot.execution_conditions.wheels_locked, False)
                self.assertIs(snapshot.execution_conditions.access_restricted, False)
                for name, value in ROUTE_GEOMETRY.items():
                    self.assertEqual(getattr(snapshot, name), value)

    async def test_real_obstacles_and_unknown(self):
        key = await self.register(raw_text="Нужен эвакуатор в Санкт-Петербурге. Передние колёса заблокированы, "
                                           "автомобиль находится в подземном паркинге с ограничением высоты")
        data = await self.parse(key)
        for flag in CLEAR:
            self.assertIs(data["execution_conditions"][flag], True)
        self.assertIn("equipment_requirements", data["missing_fields"])
        key = await self.register(raw_text="Машина не заводится. Не знаю, заблокированы ли колёса")
        data = await self.parse(key)
        self.assertEqual(data["missing_fields"], ["service_type"])
        for field in ("city", "execution_conditions", "equipment_requirements"):
            self.assertIsNone(data[field])

    async def test_structured_conflict_and_correction(self):
        key = await self.register(**ready_fields(raw_text="В Казани колёса заблокированы", **ROUTE_GEOMETRY))
        data = await self.parse(key)
        self.assertEqual(data["city"], "Москва")
        self.assertIs(data["execution_conditions"]["wheels_locked"], False)
        self.assertEqual({r["paths"][0] for r in data["blocking_reasons"]}, {"city", "execution_conditions.wheels_locked"})
        await self.update(key, 1, raw_text="В Москве колёса свободны")
        self.assertEqual((await self.parse(key))["status"], "parsed")

    async def test_details_without_changed_flags(self):
        for note, field in (
            (NOTE, None), ("Водитель ждёт у ворот", None), ("Препятствий нет", None),
            ("Есть препятствие при погрузке", "execution_conditions.details"),
            ("Нужен манипулятор", "equipment_requirements"),
            ("Подъехать невозможно", "execution_conditions.access_restricted"),
            ("Колёса заблокированы", "execution_conditions.wheels_locked"),
        ):
            with self.subTest(note=note):
                key = await self.register(**ready_fields(execution_conditions={**CLEAR, "details": note}))
                data = await self.parse(key)
                self.assertEqual(data["execution_conditions"]["details"], note)
                self.assertEqual(data["missing_fields"], [field] if field else [])
                self.assertEqual(data["status"], "needs_clarification" if field else "parsed")

    async def test_address_change_invalidates_only_its_old_point(self):
        for prefix in ("location", "destination"):
            with self.subTest(prefix=prefix):
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY))
                await self.parse(key)
                changed = await self.update(key, 1, **{f"{prefix}_address": "Другой макет"})
                self.assertIsNone(changed["validated_revision"])
                self.assertIsNone(changed[f"{prefix}_lat"])
                self.assertIsNone(changed[f"{prefix}_lon"])
                await self.parse(key)
                dispatch = RequestDispatchService(self.sessions)
                with self.assertRaises(DispatchError) as error:
                    await dispatch.claim_dispatch(key)
                self.assertEqual(error.exception.code, DispatchCode.ROUTE_GEOMETRY_REQUIRED)
                await self.update(key, 2, **{f"{prefix}_lat": 56.0, f"{prefix}_lon": 38.0})
                await self.parse(key)
                snapshot = await dispatch.claim_dispatch(key)
                self.assertEqual(getattr(snapshot, f"{prefix}_lat"), 56.0)
                self.assertEqual(snapshot.revision, 3)

    async def test_bot_category_roundtrip_with_gigachat_and_note(self):
        quote = "колёса не заблокированы"
        facts = {
            "service_type": fact("towing", "Нужен эвакуатор"),
            "city": fact(SPB, "СПб"), "vehicle_category": fact("легковой автомобиль", "легковой автомобиль"),
            "execution_conditions": {"details": fact(quote, quote)},
        }
        key = await self.register(raw_text=B)
        with (patch("routers.requests.settings", fake_settings()),
              patch("services.request_extraction.create_nlp_adapter",
                    lambda settings: create_nlp_adapter(settings, transport=SimulatedTransport([B], [facts])))):
            data = await self.parse(key)
            await self.update(key, 1, **{k: v for k, v in ready_fields(**ROUTE_GEOMETRY, city=SPB).items()
                                        if k not in {"source_channel", "equipment_requirements"}})
            final = await self.parse(key)
        self.assertNotIn({"code": "blocking_conflict", "paths": ["vehicle_category"]}, final["blocking_reasons"])
        self.assertIs(data["execution_conditions"]["wheels_locked"], False)
        self.assertEqual(final["execution_conditions"], {**CLEAR, "details": quote})
        self.assertEqual(final["status"], "parsed")

    async def test_conflicting_text_cannot_silently_confirm_a_structured_flag(self):
        key = await self.register(**ready_fields(raw_text="Колёса свободны, но одно колесо заклинило"))
        data = await self.parse(key)
        self.assertIs(data["execution_conditions"]["wheels_locked"], False)
        self.assertEqual(data["status"], "needs_clarification")
        self.assertIn("execution_conditions.wheels_locked", data["missing_fields"])

    async def test_partial_coordinate_cannot_be_paired_with_an_old_address_point(self):
        key = await self.register(**ready_fields(**ROUTE_GEOMETRY))
        res = await self.client.patch(f"{API}/{key}", json={"location_address": "Новая точка", "location_lat": 56})
        self.assertEqual(res.status_code, 422)
        data = await self.update(key, 1, location_address="Новая точка", location_lat=56, location_lon=38)
        self.assertEqual((data["location_lat"], data["location_lon"]), (56, 38))
        self.assertEqual(data["destination_lat"], ROUTE_GEOMETRY["destination_lat"])

    async def parse_provider(self, key, text, fields):
        transport = SimulatedTransport([text], [fields])
        with (patch("routers.requests.settings", fake_settings()),
              patch("services.request_extraction.create_nlp_adapter",
                    lambda settings: create_nlp_adapter(settings, transport=transport))):
            return await self.parse(key)

    async def assert_blocked(self, key, data, field):
        self.assertEqual(data["status"], "needs_clarification")
        self.assertTrue(any(field in item["paths"] for item in data["blocking_reasons"]), data["blocking_reasons"])
        with self.assertRaises(DispatchError) as error:
            await RequestDispatchService(self.sessions).claim_dispatch(key)
        self.assertEqual(error.exception.code, DispatchCode.NOT_READY)

    async def test_r01_substantive_loading_note(self):
        for note in ("Машина зажата между двумя автомобилями. Погрузка только боковым захватом.",
                     "Машина зажата между двумя автомобилями", "Подача по особой схеме",
                     "Подъехать можно. Погрузка по особой схеме"):
            with self.subTest(note=note):
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, execution_conditions={**CLEAR, "details": note}))
                data = await self.parse(key)
                await self.assert_blocked(key, data, "execution_conditions.details")
                self.assertEqual(data["execution_conditions"]["details"], note)
                self.assertNotIn("equipment_requirements", data["missing_fields"])
                await self.update(key, 1, execution_conditions={"details": "Препятствий нет"})
                await self.parse(key)
                self.assertEqual((await RequestDispatchService(self.sessions).claim_dispatch(key)).revision, 2)

    async def test_r02_explicit_dollies_in_note(self):
        note = "Нужны подкатные тележки"
        key = await self.register(**ready_fields(**ROUTE_GEOMETRY, execution_conditions={**CLEAR, "details": note}))
        data = await self.parse(key)
        await self.assert_blocked(key, data, "equipment_requirements")
        self.assertEqual(data["missing_fields"], ["equipment_requirements"])
        await self.update(key, 1, equipment_requirements=["wheel_dollies"])
        await self.parse(key)
        snap = await RequestDispatchService(self.sessions).claim_dispatch(key)
        self.assertEqual(snap.equipment_requirements, ("wheel_dollies",))
        self.assertEqual(snap.execution_conditions.details, note)

    async def test_r03_height_limit(self):
        for text in ("Подъехать можно только эвакуатору высотой до 2 м",
                     "Подъехать можно только на эвакуаторе высотой до 2 м."):
            with self.subTest(text=text):
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text,
                                                         execution_conditions={"wheels_locked": False}))
                data = await self.parse(key)
                await self.assert_blocked(key, data, "equipment_requirements")
                self.assertIs(data["execution_conditions"]["access_restricted"], True)
                row, _ = await self.snapshot(key)
                self.assertIn("до 2 м", row["parsed_data"]["nlp_result"]["evidence"]["execution_conditions.access_restricted"])

    async def test_r04_access_depends_on_removing_block(self):
        text = "Подъехать можно, если уберут бетонный блок. Колёса свободные."
        key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text, execution_conditions={}))
        data = await self.parse(key)
        await self.assert_blocked(key, data, "execution_conditions.access_restricted")
        self.assertIsNone(data["execution_conditions"]["access_restricted"])
        self.assertIs(data["execution_conditions"]["wheels_locked"], False)

    async def test_r05_front_wheels_only(self):
        text = "Колёса свободные, но только передние. Подъезд свободен."
        key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text, execution_conditions={}))
        data = await self.parse(key)
        await self.assert_blocked(key, data, "execution_conditions.wheels_locked")
        self.assertIsNone(data["execution_conditions"]["wheels_locked"])
        self.assertIs(data["execution_conditions"]["access_restricted"], False)

    async def test_r06_preserve_provider_access_conflict(self):
        for text in ("Машина стоит в узком гараже, эвакуатор туда не войдёт.",
                     "Габариты эвакуатора превышают ширину арки."):
            with self.subTest(text=text):
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text))
                data = await self.parse_provider(key, text, {"execution_conditions": {"access_restricted": fact(True, text)}})
                path = "execution_conditions.access_restricted"
                await self.assert_blocked(key, data, path)
                self.assertIs(data["execution_conditions"]["access_restricted"], False)
                row, _ = await self.snapshot(key)
                self.assertEqual(row["field_sources"][path]["source"], "structured")
                nlp = row["parsed_data"]["nlp_result"]
                self.assertIs(nlp["fields"]["execution_conditions"]["access_restricted"], True)
                self.assertEqual(nlp["evidence"][path], text)
                self.assertIn({"code": "blocking_conflict", "paths": [path]}, data["blocking_reasons"])

    async def test_r07_multiple_equipment_requirements(self):
        for quote in ("Нужны подкатные тележки и низкопрофильная платформа.",
                      "Нужны тележки и низкопрофильная платформа."):
            with self.subTest(quote=quote):
                text = "Колёса заблокированы. " + quote
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text,
                    execution_conditions={**CLEAR, "wheels_locked": True}, equipment_requirements=["wheel_dollies"]))
                codes = ["wheel_dollies", "low_profile_platform"]
                data = await self.parse_provider(key, text, {"equipment_requirements": fact(codes, quote)})
                await self.assert_blocked(key, data, "equipment_requirements")
                self.assertEqual(data["equipment_requirements"], ["wheel_dollies"])
                row, _ = await self.snapshot(key)
                nlp = row["parsed_data"]["nlp_result"]
                self.assertEqual(nlp["fields"]["equipment_requirements"], codes)
                self.assertEqual(nlp["evidence"]["equipment_requirements"], quote)

    async def check_pickup(self, text, expected, provider=None):
        payload = ready_fields(**ROUTE_GEOMETRY, raw_text=text)
        del payload["city"]
        key = await self.register(**payload)
        data = await self.parse_provider(key, text, provider) if provider else await self.parse(key)
        self.assertEqual(data["city"], expected)
        if expected is None:
            await self.assert_blocked(key, data, "city")
            return
        row, _ = await self.snapshot(key)
        self.assertEqual(row["field_sources"]["city"], {"source": "nlp", "revision": 1, "evidence_path": "city"})
        quote = row["parsed_data"]["nlp_result"]["evidence"]["city"]
        self.assertIn(quote, text)
        if provider and provider["city"]["value"] == expected:
            self.assertEqual(quote, provider["city"]["evidence"])
        self.assertEqual((await RequestDispatchService(self.sessions).claim_dispatch(key)).city, expected)

    async def test_r08_pickup_not_customer_or_destination(self):
        for text in ("Автомобиль в Туле. В Москве находится заказчик.", "Автомобиль в Туле, заказчик в Москве"):
            with self.subTest(text=text):
                await self.check_pickup(text, "Тула", {"city": fact("Тула", "в Туле")})
                await self.check_pickup(text, "Тула")
        for text, city in (("Машина в Казани, отвезти нужно в Нижний Новгород", "Казань"),
                           ("Позвонил из Москвы, автомобиль находится в Твери", "Тверь"),
                           ("Заказчик в Москве", None), ("Машина в Москве или в Туле", None),
                           ("В Москве находится заказчик. Машина в Торжке.", None)):
            with self.subTest(text=text):
                await self.check_pickup(text, city)

    async def test_r09_open_city_with_locative_evidence(self):
        for name, quote in (("Тула", "в Туле"), ("Торжок", "в Торжке"), ("Балашиха", "в Балашихе"),
                            ("Псков", "в Пскове"), ("Сочи", "в Сочи")):
            with self.subTest(name=name):
                await self.check_pickup(f"Автомобиль находится {quote}.", name, {"city": fact(name, quote)})
        await self.check_pickup("Автомобиль в Торжке, клиент в Москве", "Торжок", {"city": fact("Торжок", "в Торжке")})
        await self.check_pickup("Автомобиль в Торжке, клиент в Москве", None, {"city": fact("Москва", "в Москве")})

    async def test_context_never_certifies_an_unsafe_pickup(self):
        for text, field in (
            ("Подъехать можно, но только после 18:00", "access_restricted"),
            ("Подъезд свободен для легковой машины, эвакуатор не проедет", "access_restricted"),
            ("Колёса свободны, кроме заднего", "wheels_locked"),
            ("Не уверен, что колёса не заблокированы", "wheels_locked"),
            ("Нельзя сказать, что подъезд не затруднён", "access_restricted"),
            ("Не все колёса свободны", "wheels_locked"),
            ("Колёса свободны, но автомобиль стоит в узком гараже", "details"),
            ("Машина зажата между двумя автомобилями", "details"),
        ):
            with self.subTest(text=text):
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text))
                data = await self.parse(key)
                await self.assert_blocked(key, data, f"execution_conditions.{field}")
        for text in ("Три колеса свободны, одно заклинило", "Подъезд свободен, но нужны подкатные тележки",
                     "Нужны тележки и низкопрофильная платформа"):
            with self.subTest(text=text):
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text, execution_conditions={}))
                data = await self.parse(key)
                await self.assert_blocked(key, data, "equipment_requirements")
                if "заклинило" in text:
                    self.assertIs(data["execution_conditions"]["wheels_locked"], True)

    async def test_safe_comments_and_loading_notes(self):
        for text, note in (("Позвоните заранее", "Водитель ждёт у ворот"),
                           ("Колёса свободны и подъехать можно", "Препятствий для подъезда нет"),
                           ("Подъезд не затруднён", "Колёса не заблокированы, подъезд свободен"),
                           ("Манипулятор не нужен", "Специальная техника не требуется")):
            with self.subTest(note=note):
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text,
                                                         execution_conditions={**CLEAR, "details": note}))
                self.assertEqual((await self.parse(key))["blocking_reasons"], [])
                self.assertEqual((await RequestDispatchService(self.sessions).claim_dispatch(key)).execution_conditions.details, note)

    async def test_unresolved_qualifiers_with_prepopulated_form(self):
        for text, field in (
            ("Подъезд свободен. Но только легковым.", "access_restricted"),
            ("До 18:00 подъехать можно", "access_restricted"),
            ("Подъезд свободен, но ворота на замке", "access_restricted"),
            ("Подъехать можно, но стоят бетонные ограждения", "access_restricted"),
            ("Только передние колёса свободны", "wheels_locked"),
            ("Колёса не заблокированы за исключением одного", "wheels_locked"),
            ("Подъехать можно, кроме выходных", "access_restricted"),
        ):
            with self.subTest(text=text):
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text))
                data = await self.parse(key)
                await self.assert_blocked(key, data, f"execution_conditions.{field}")
                row, _ = await self.snapshot(key)
                self.assertNotIn(f"execution_conditions.{field}", row["parsed_data"]["nlp_result"]["evidence"])

    async def test_other_equipment_cannot_be_covered_by_dollies(self):
        for text in ("Нужны подкатные тележки и кран", "Нужны тележки и низкопрофильная платформа",
                     "Нужны тележки, а также лебёдка", "Нужны подкатные тележки. Нужен манипулятор"):
            with self.subTest(text=text):
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text,
                                                         equipment_requirements=["wheel_dollies"]))
                await self.assert_blocked(key, await self.parse(key), "equipment_requirements")

    async def test_safety_evidence_is_scoped_to_the_assertion(self):
        for text, field, quote in (
            ("Возможно, эвакуатор не пройдёт под аркой", "access_restricted", "эвакуатор не пройдёт под аркой"),
            ("Не уверен, что колесо заклинило", "wheels_locked", "колесо заклинило"),
            ("Колёса вроде свободны", "wheels_locked", "Колёса вроде свободны"),
            ("Подъехать можно только ночью", "access_restricted", "Подъехать можно"),
        ):
            with self.subTest(text=text):
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text, execution_conditions={}))
                data = await self.parse_provider(key, text, {"execution_conditions": {field: fact("не " in text or "заклинило" in text, quote)}})
                await self.assert_blocked(key, data, f"execution_conditions.{field}")
                self.assertIsNone((data["execution_conditions"] or {}).get(field))
                self.assertNotIn("equipment_requirements", data["missing_fields"])

    async def test_unclassified_loading_context_prevents_claim(self):
        for text in ("Въезд по пропуску", "Погрузка только краном", "Подъезд свободен. Ворота на замке.",
                     "Машина в подземном паркинге, высота въезда 1,8 м", "Эвакуатор не помещается под аркой.",
                     "Свободны только задние колёса", "Нужны подкатные тележки и выдвижные аппарели"):
            with self.subTest(text=text):
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text,
                    equipment_requirements=["wheel_dollies"] if "тележки" in text else []))
                data = await self.parse(key)
                self.assertIn("execution_conditions.details", data["missing_fields"])
                await self.assert_blocked(key, data, "execution_conditions.details")

    async def test_clear_access_and_equipment_exceptions(self):
        for note in ("Водитель на месте", "Нужен обычный эвакуатор", "Нет ограничений по высоте",
                     "Подъезд свободен для эвакуатора", "Нужны подкатные тележки, кран не нужен"):
            with self.subTest(note=note):
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text="После ДТП колёса не заблокированы",
                    execution_conditions={**CLEAR, "details": note},
                    equipment_requirements=["wheel_dollies"] if "тележки" in note else []))
                self.assertEqual((await self.parse(key))["blocking_reasons"], [])
                self.assertEqual((await RequestDispatchService(self.sessions).claim_dispatch(key)).execution_conditions.details, note)

    async def test_unresolved_pickup_never_defaults_to_a_secondary_city(self):
        for text in ("Автомобиль в Торжке. Москва.", "В Москву нужно отвезти автомобиль",
                     "Машина в Торжке, заявка из Москвы", "В Москве находится заказчик"):
            with self.subTest(text=text):
                await self.check_pickup(text, None)
        await self.check_pickup("Забрать в Туле и отвезти в Москву", "Тула")
        await self.check_pickup("В Петербурге нужен эвакуатор для клиента", SPB)

    async def test_provider_observation_is_not_just_a_topic(self):
        text = "Нужен эвакуатор"
        key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text, execution_conditions={}))
        data = await self.parse_provider(key, text, {"execution_conditions": {"access_restricted": fact(True, text)}})
        self.assertNotIn("equipment_requirements", data["missing_fields"])
        await self.assert_blocked(key, data, "execution_conditions.access_restricted")
        text = "Ширины ворот недостаточно для въезда"
        key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text))
        data = await self.parse_provider(key, text, {"execution_conditions": {"access_restricted": fact(True, text)}})
        await self.assert_blocked(key, data, "execution_conditions.access_restricted")

    async def test_negated_height_is_not_an_obstacle(self):
        for text in ("Отсутствуют ограничения по высоте", "Ограничений по высоте нет"):
            with self.subTest(text=text):
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text,
                                                         execution_conditions={**CLEAR, "details": text}))
                self.assertEqual((await self.parse(key))["blocking_reasons"], [])
                self.assertFalse((await RequestDispatchService(self.sessions).claim_dispatch(key)).equipment_requirements)

    async def test_dispatch_rechecks_legacy_pickup_after_upgrade(self):
        # Reproduce an old, internally consistent parsed card with a wrong city.
        payload = ready_fields(raw_text="В Москве", **ROUTE_GEOMETRY)
        del payload["city"]
        key = await self.register(**payload)
        self.assertEqual((await self.parse(key))["status"], "parsed")
        await self.adjust_attempt(key, raw_text="Автомобиль в Туле. В Москве находится заказчик.")
        with self.assertRaises(DispatchError) as error:
            await RequestDispatchService(self.sessions).claim_dispatch(key)
        self.assertEqual(error.exception.code, DispatchCode.NOT_READY)
        self.assertEqual((await self.parse(key))["city"], "Тула")
        self.assertEqual((await RequestDispatchService(self.sessions).claim_dispatch(key)).city, "Тула")

    async def test_preserve_clear_provider_statement_beyond_mock_templates(self):
        for name, quote in (("access_restricted", "Доступ к автомобилю беспрепятственный"),
                            ("wheels_locked", "Все четыре колеса вращаются без сопротивления")):
            with self.subTest(name=name):
                conditions = {k: v for k, v in CLEAR.items() if k != name}
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=quote, execution_conditions=conditions))
                fields = {"execution_conditions": {name: fact(False, quote)}}
                data = await self.parse_provider(key, quote, fields)
                self.assertIs(data["execution_conditions"][name], False)
                row, _ = await self.snapshot(key)
                path = f"execution_conditions.{name}"
                self.assertEqual(row["parsed_data"]["nlp_result"]["evidence"][path], quote)
                self.assertEqual(row["field_sources"][path]["source"], "nlp")
                await RequestDispatchService(self.sessions).claim_dispatch(key)
                conditional = quote + " только при выполнении условия"
                key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=conditional, execution_conditions=conditions))
                await self.assert_blocked(key, await self.parse_provider(key, conditional, fields), path)

    async def test_mock_retains_full_equipment_note(self):
        text = "Нужны тележки и низкопрофильная платформа"
        key = await self.register(**ready_fields(**ROUTE_GEOMETRY, raw_text=text, equipment_requirements=["wheel_dollies"]))
        data = await self.parse(key)
        await self.assert_blocked(key, data, "equipment_requirements")
        self.assertEqual(data["execution_conditions"]["details"], text)
