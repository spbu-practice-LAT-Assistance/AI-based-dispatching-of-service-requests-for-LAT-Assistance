"""Regression cases for Module 1 processing and its admission boundary."""
import uuid
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import select

import test_request_parse as parse_fixtures
import test_request_processing as processing_fixtures
from models.dispatch_operation import DispatchOperation
from nlp_config import NLPSettings
from routers.assignments import get_assignment_service
from services.gigachat import GigaChatNLPAdapter
from services.nlp import NLPDiagnostic, NLPInvalidResult
from services.nlp_semantics import contradicted_nlp_paths
from services.nlp_text import minimize_nlp_text, sensitive_nlp_text_category
from services.request_dispatch import RequestDispatchService
from test_evaluation_external import SimulatedTransport, fake_settings
from test_request_dispatch import ROUTE_GEOMETRY


API = "/api/v1/requests"
WRAPPED_PHONE = "+1 (202)\n555-0104"
UNICODE_PHONE = "+1‑202‑555‑0104"
SEMANTIC_TEXT = "Москва. Нужен эвакуатор. Колёса не заблокированы. Доступ не ограничен. Пробило шину."


def fact(value, evidence):
    return {"value": value, "evidence": evidence}


class NLPValidationRegressionTest(IsolatedAsyncioTestCase):
    async def extract(self, text, fields, *, prepared=None):
        expected = prepared if prepared is not None else text
        transport = SimulatedTransport([expected], [fields])
        adapter = GigaChatNLPAdapter(fake_settings(), transport=transport)
        try:
            return await adapter.extract(text, 1)
        finally:
            await adapter.aclose()
            self.assertEqual(transport.sent, [expected])
            self.assertTrue(transport.closed)

    async def test_only_explicit_unambiguous_contradictions_are_rejected(self):
        for path, value, text, quote, rejected in (
            ("city", "Казань", "Москва. Нужен эвакуатор.", "Москва", True),
            ("city", "Санкт-Петербург", "СПб. Нужен эвакуатор.", "СПб", False),
            ("city", "Казань", "Стою в Казани.", "в Казани", False),
            ("city", "Казань", "Вчера ездил в Москву.", "в Москву", False),
            ("city", "Казань", "Москва. Самара.", "Москва", False),
            ("vehicle_year", 2021, "Авто 2019 года.", "Авто 2019 года", True),
            ("vehicle_year", 2021, "Авто 2019 года. Год выпуска: 2020.", "Авто 2019 года", False),
            ("vehicle_year", 2021, "В заявке № 2019.", "2019", False),
            ("service_type", "towing", "Эвакуация ТС.", "Эвакуация ТС", False),
            ("service_type", "wheel_change", "Нужен эвакуатор.", "Нужен эвакуатор", True),
            ("issue_type", "battery", "Пробило шину.", "Пробило шину", False),
            ("execution_conditions.wheels_locked", True, "Колёса не заблокированы.",
             "КОЛЕСА  НЕ ЗАБЛОКИРОВАНЫ", True),
            ("execution_conditions.access_restricted", False, "Доступ ограничен.", "Доступ ограничен", True),
            ("execution_conditions.access_restricted", False, "Если доступ ограничен, позвоню.",
             "доступ ограничен", False),
            ("execution_conditions.access_restricted", False, "Не уверен: доступ ограничен.",
             "доступ ограничен", False),
        ):
            with self.subTest(path=path, text=text):
                parent, dot, leaf = path.partition(".")
                fields = {parent: {leaf: fact(value, quote)} if dot else fact(value, quote)}
                extraction = await self.extract(text, fields)
                self.assertEqual(contradicted_nlp_paths(extraction, text), {path} if rejected else set())

    async def test_phone_masks_minimized_text_and_transport_payload(self):
        for phone in (WRAPPED_PHONE, UNICODE_PHONE, "+1 (202)\r\n 555‑0104"):
            with self.subTest(phone=phone):
                raw = f"Нужен эвакуатор; {phone}"
                expected = "Нужен эвакуатор; [СКРЫТО]"
                self.assertEqual(minimize_nlp_text(raw), expected)
                self.assertEqual(sensitive_nlp_text_category(phone), "phone")
                result = await self.extract(raw, {"service_type": fact("towing", "Нужен эвакуатор")},
                                            prepared=expected)
                self.assertEqual(result.evidence, {"service_type": "Нужен эвакуатор"})
        for control in ("Авто 2019 года", "Год 2019. Пробег 102315.", "Модель 2107, двигатель 1.6"):
            self.assertEqual(minimize_nlp_text(control), control)

    async def test_wrapped_phone_cannot_supply_or_bridge_evidence(self):
        for quote in ("202", "До после"):
            with self.subTest(quote=quote), self.assertRaises(NLPInvalidResult) as failure:
                await self.extract(f"До {WRAPPED_PHONE} после",
                                   {"issue_description": fact("Учебное описание", quote)},
                                   prepared="До [СКРЫТО] после")
            self.assertEqual(failure.exception.diagnostic, NLPDiagnostic.EVIDENCE_QUOTE_NOT_FOUND)
        result = await self.extract(
            f"{WRAPPED_PHONE}. Колёса\tсвободны",
            {"execution_conditions": {"wheels_locked": fact(False, "КОЛЁСА  СВОБОДНЫ")}},
            prepared="[СКРЫТО]. Колёса\tсвободны",
        )
        self.assertEqual(result.evidence, {"execution_conditions.wheels_locked": "Колёса\tсвободны"})

    async def test_private_phone_in_extracted_values_or_evidence_is_rejected(self):
        for phone, evidence in ((WRAPPED_PHONE, "Нужен эвакуатор"), (UNICODE_PHONE, UNICODE_PHONE)):
            with self.subTest(phone=phone), self.assertRaises(NLPInvalidResult) as failure:
                await self.extract("Нужен эвакуатор", {"issue_description": fact(phone, evidence)})
            self.assertEqual(failure.exception.diagnostic, NLPDiagnostic.SENSITIVE_DATA)
            self.assertNotIn(phone, str(failure.exception))


@skipUnless(processing_fixtures.DATABASE_URL, "Set LAT_PROCESSING_TEST_DATABASE_URL for isolated PostgreSQL tests")
class Module1ValidationPostgresTest(processing_fixtures.RequestProcessingPostgresFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch.object(processing_fixtures.database, "async_session", self.sessions))
        self.enterContext(patch("routers.requests.settings", NLPSettings(_env_file=None, NLP_PROVIDER="mock")))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=processing_fixtures.app), base_url="http://synthetic",
        ))

    async def create(self, **payload):
        response = await self.client.post(API, json=parse_fixtures.ready_fields(**payload))
        self.assertEqual(response.status_code, 201, response.text)
        return uuid.UUID(response.json()["id"])

    async def parse(self, request_id, nlp=None):
        url = f"{API}/{request_id}/parse"
        if nlp is None:
            return await self.client.post(url)
        with patch("routers.requests.extract_request_nlp", new=AsyncMock(return_value=nlp)):
            return await self.client.post(url)

    async def dispatch_record(self, request_id):
        async with self.sessions() as db:
            return await db.scalar(select(DispatchOperation).where(DispatchOperation.request_id == request_id))

    async def test_contradictions_are_removed_without_losing_independent_facts(self):
        payload = parse_fixtures.ready_fields(raw_text=SEMANTIC_TEXT)
        payload.pop("city")
        payload.pop("execution_conditions")
        created = await self.client.post(API, json=payload)
        self.assertEqual(created.status_code, 201)
        request_id = uuid.UUID(created.json()["id"])
        result = parse_fixtures.result(
            fields={"city": "Казань", "issue_type": "flat_tire",
                    "execution_conditions": {"wheels_locked": True, "access_restricted": False}},
            evidence={"city": "Москва", "issue_type": "Пробило шину",
                      "execution_conditions.wheels_locked": "Колёса не заблокированы",
                      "execution_conditions.access_restricted": "Доступ не ограничен"},
        )
        response = await self.parse(request_id, result)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["status"], body["validated_revision"]), ("needs_clarification", 1))
        self.assertIn("city", body["missing_fields"])
        self.assertIn({"code": "rejected_nlp_fact", "paths": ["city"]}, body["blocking_reasons"])
        row, _ = await self.snapshot(request_id)
        stored = row["parsed_data"]["nlp_result"]
        self.assertIsNone(row["city"])
        self.assertNotIn("city", row["field_sources"])
        self.assertNotIn("execution_conditions.wheels_locked", row["field_sources"])
        self.assertEqual(row["issue_type"], "flat_tire")
        self.assertEqual(stored["fields"], {
            "issue_type": "flat_tire", "execution_conditions": {"access_restricted": False},
        })
        self.assertEqual(stored["evidence"], {
            "issue_type": "Пробило шину", "execution_conditions.access_restricted": "Доступ не ограничен",
        })
        for path in stored["evidence"]:
            self.assertEqual(row["field_sources"][path], {"source": "nlp", "revision": 1, "evidence_path": path})
        self.assertNotIn("evidence", body["parsed_data"])

    async def test_structured_and_operator_values_survive_conflicting_extraction(self):
        request_id = await self.create(raw_text=SEMANTIC_TEXT, issue_type="flat_tire")
        initial, _ = await self.snapshot(request_id)
        sources = initial["field_sources"] | {"issue_type": {"source": "operator_confirmed", "revision": 1}}
        await self.adjust_attempt(request_id, field_sources=sources)
        result = parse_fixtures.result(
            fields={"city": "Казань", "issue_type": "battery"},
            evidence={"city": "Москва", "issue_type": "Пробило шину"},
        )
        response = await self.parse(request_id, result)
        self.assertEqual(response.status_code, 200)
        row, _ = await self.snapshot(request_id)
        self.assertEqual((row["city"], row["issue_type"]), ("Москва", "flat_tire"))
        self.assertEqual(row["field_sources"]["city"], sources["city"])
        self.assertEqual(row["field_sources"]["issue_type"], sources["issue_type"])
        self.assertNotIn("city", row["parsed_data"]["nlp_result"]["fields"])
        self.assertTrue(any(conflict["field"] == "city" and conflict["blocking"] for conflict in row["conflicts"]))

    async def test_future_and_malformed_sources_fail_with_safe_paths(self):
        marker = "synthetic-unknown-field"
        for entry, path in (
            ({"source": "structured", "revision": 2, "input_path": "issue_description"}, "issue_description"),
            ({"source": "operator_confirmed", "revision": 2}, "issue_description"),
            ({"source": "legacy_unknown", "revision": 2}, "issue_description"),
            ({"source": marker, "revision": 1}, "issue_description"),
            ({"source": "structured", "revision": "1"}, "issue_description"),
            (None, marker),
        ):
            with self.subTest(entry=entry, path=path):
                request_id = await self.create(issue_description="Синтетическое примечание")
                row, _ = await self.snapshot(request_id)
                sources = row["field_sources"] | {path: entry}
                await self.adjust_attempt(request_id, field_sources=sources)
                failed = await self.parse(request_id)
                self.assertEqual((failed.status_code, failed.json()), (502, {"detail": "result_validation_error"}))
                saved, history = await self.snapshot(request_id)
                self.assertEqual(saved["status"], processing_fixtures.RequestStatus.PROCESSING_ERROR)
                error = {"code": "result_validation_error", "retryable": False, "stage": "validation"}
                if path == "issue_description":
                    error["paths"] = [path]
                self.assertEqual(saved["processing_error"], error)
                self.assertEqual(saved["field_sources"], sources)
                self.assertEqual(saved["issue_description"], row["issue_description"])
                self.assertEqual(saved["revision"], 1)
                for key in ("validated_revision", "attempt_id", "attempt_started_at", "attempt_expires_at", "parsed_data"):
                    self.assertIsNone(saved[key])
                self.assertEqual(history[-1][3:], ("result_validation_error", 1))
                self.assertNotIn(marker, str(saved["processing_error"]))

    async def test_read_projection_retracts_invalid_stamp_without_changing_storage(self):
        request_id = await self.create(issue_description="Сохранённое примечание", **ROUTE_GEOMETRY)
        self.assertEqual((await self.parse(request_id)).json()["validated_revision"], 1)
        original, _ = await self.snapshot(request_id)
        cases = (
            ({"source": "structured", "revision": 2, "input_path": "issue_description"}, ["issue_description"]),
            ({"source": "nlp", "revision": 1, "evidence_path": "issue_description"}, ["issue_description"]),
            ({"source": "nlp", "revision": 2, "evidence_path": "issue_description"}, ["issue_description"]),
            (["synthetic-malformed-provenance"], ["issue_description"]),
        )
        for entry, paths in cases:
            with self.subTest(entry=entry):
                sources = original["field_sources"] | {"issue_description": entry}
                await self.adjust_attempt(request_id, field_sources=sources)
                before = await self.snapshot(request_id)
                response = await self.client.get(f"{API}/{request_id}")
                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertIsNone(body["validated_revision"])
                self.assertEqual(body["blocking_reasons"], [{"code": "untrusted_source", "paths": paths}])
                self.assertEqual(body["issue_description"], "Сохранённое примечание")
                assignment = await self.client.post(f"{API}/{request_id}/assign")
                self.assertEqual((assignment.status_code, assignment.json()), (409, {"detail": "request_not_ready"}))
                self.assertIsNone(await self.dispatch_record(request_id))
                self.assertEqual(await self.snapshot(request_id), before)

    async def test_geometry_denial_leaves_request_editable_and_reparse_grants_snapshot(self):
        dispatch = RequestDispatchService(self.sessions)
        for missing in (
            {}, {"location_lat": None, "location_lon": None}, {"destination_lat": None, "destination_lon": None},
        ):
            with self.subTest(missing=missing):
                geometry = ROUTE_GEOMETRY | missing if missing else {}
                request_id = await self.create(**geometry)
                url = f"{API}/{request_id}"
                parsed = (await self.parse(request_id)).json()
                self.assertEqual((parsed["status"], parsed["revision"], parsed["validated_revision"]), ("parsed", 1, 1))
                self.assertEqual((parsed["missing_fields"], parsed["blocking_reasons"]), ([], []))
                before = await self.snapshot(request_id)
                handoff = AsyncMock(side_effect=dispatch.claim_dispatch)
                with patch.dict(processing_fixtures.app.dependency_overrides, {
                    get_assignment_service: lambda: SimpleNamespace(start_assignment=handoff),
                }):
                    paths = list(missing or ROUTE_GEOMETRY)
                    for _ in range(2):
                        denied = await self.client.post(f"{url}/assign")
                        self.assertEqual(denied.status_code, 409)
                        self.assertEqual(denied.json(), {"detail": {"code": "route_geometry_required", "paths": paths}})
                    self.assertEqual(await self.snapshot(request_id), before)
                    self.assertIsNone(await self.dispatch_record(request_id))

                    patch_response = await self.client.patch(url, json={"expected_revision": 1, **ROUTE_GEOMETRY})
                    self.assertEqual(patch_response.status_code, 200)
                    self.assertEqual(patch_response.json()["revision"], 2)
                    self.assertIsNone(patch_response.json()["validated_revision"])
                    denied = await self.client.post(f"{url}/assign")
                    self.assertEqual((denied.status_code, denied.json()), (409, {"detail": "request_not_ready"}))

                self.assertEqual((await self.parse(request_id)).json()["validated_revision"], 2)
                snapshot = await dispatch.claim_dispatch(request_id)
                self.assertEqual((snapshot.revision, snapshot.validated_revision), (2, 2))
                self.assertEqual({key: getattr(snapshot, key) for key in ROUTE_GEOMETRY}, ROUTE_GEOMETRY)
                self.assertEqual((await self.dispatch_record(request_id)).request_revision, 2)

    async def test_geometry_uses_existing_coordinate_and_address_contracts(self):
        for invalid in ({"destination_lon": None}, {"location_lat": 91}):
            with self.subTest(invalid=invalid):
                response = await self.client.post(API, json=parse_fixtures.ready_fields(**(ROUTE_GEOMETRY | invalid)))
                self.assertEqual(response.status_code, 422)
        request_id = await self.create(destination_address=None, **ROUTE_GEOMETRY)
        parsed = (await self.parse(request_id)).json()
        self.assertEqual(parsed["status"], "needs_clarification")
        refused = await self.client.post(f"{API}/{request_id}/assign")
        self.assertEqual((refused.status_code, refused.json()), (409, {"detail": "request_not_ready"}))
        self.assertIsNone(await self.dispatch_record(request_id))

        bounds = dict(location_lat=90, location_lon=180, destination_lat=-90, destination_lon=-180)
        request_id = await self.create(**bounds)
        self.assertEqual((await self.parse(request_id)).json()["status"], "parsed")
        snapshot = await RequestDispatchService(self.sessions).claim_dispatch(request_id)
        self.assertEqual({key: getattr(snapshot, key) for key in bounds}, bounds)
