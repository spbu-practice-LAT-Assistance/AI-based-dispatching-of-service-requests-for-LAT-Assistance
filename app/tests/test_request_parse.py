import asyncio
import json
import time
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import AsyncMock, Mock, patch

import httpx
from pydantic import ValidationError
from sqlalchemy import delete, func, select

import test_request_processing as fixtures
from models.assignment import Assignment, AssignmentAttempt, Recommendation
from nlp_config import NLPSettings
from schemas.nlp import NLPResult
from schemas.request import ServiceRequestListResponse, ServiceRequestResponse
from services.nlp import NLPConfigurationError, NLPInvalidResult, NLPProviderUnavailable, NLPTimeout
from services.nlp_factory import create_nlp_adapter
from services.request_extraction import extract_request_nlp
from services.request_merge import merge_request_fields
from services.request_validation import ReadinessRevisionMismatch


API = "/api/v1/requests"
SAFE_TEXT = "После ДТП нужен эвакуатор. Колёса свободны. Подъезд свободен."
SENSITIVE_TEXT = "Адрес: Учебная 77; test-contact@example.test"
PRIVATE_DETAIL = "synthetic-internal-exception"


def ready_fields(**overrides):
    return {
        "source_channel": "api", "service_type": "Эвакуация ТС", "city": "Москва",
        "location_address": "Учебный проезд, 7", "destination_address": "Учебный бокс Маяк",
        "vehicle_category": "passenger_car", "execution_conditions": {"wheels_locked": False, "access_restricted": False},
        "equipment_requirements": [], **overrides,
    }


def result(revision=1, *, fields=None, evidence=None, provider="mock", score=None):
    return NLPResult(
        schema_version=1, provider=provider, input_revision=revision, fields=fields or {},
        evidence=evidence or {}, ai_confidence_score=score,
    )


def stored(nlp_result=None, *, revision=1, ready=False):
    return {
        "storage_version": 1,
        "nlp_result": nlp_result.model_dump(mode="json", exclude_unset=True) if nlp_result else None,
        "readiness": {
            "checked_revision": revision, "ready": ready,
            "blocking_reasons": [] if ready else [{"code": "missing_field", "paths": ["city"]}],
        },
    }


def private_extraction(revision=1):
    return result(revision, fields={
        "city": "Учебноград", "vehicle_vin": "Учебный VIN", "vehicle_license_plate": "Учебный госномер",
        "location_address": "Учебный адрес", "destination_address": "Учебный адрес назначения",
    }, evidence={path: f"Учебная цитата для {path}" for path in (
        "city", "vehicle_vin", "vehicle_license_plate", "location_address", "destination_address",
    )})


class ParseProjectionTest(TestCase):
    def response(self, data, **overrides):
        return ServiceRequestResponse.model_validate({
            "id": uuid.uuid4(), "status": "needs_clarification", "priority": "medium", "source_channel": "api",
            "revision": 1, "validated_revision": 1, "parsed_data": data, **overrides,
        })

    def test_historical_flat_result_stays_public(self):
        response = self.response({"city": "Учебноград", "additional_services": ["taxi"]})
        self.assertEqual(response.parsed_data, {"city": "Учебноград", "additional_services": ["taxi"]})
        self.assertIsNone(response.blocking_reasons)

    def test_distinct_storage_formats_share_the_safe_v1_projection(self):
        nlp = private_extraction()
        direct = self.response(nlp.model_dump(mode="json", exclude_unset=True))
        wrapped = self.response(stored(nlp))
        self.assertEqual(direct.parsed_data, wrapped.parsed_data)
        self.assertEqual(wrapped.parsed_data["fields"], {"city": "Учебноград"})
        self.assertNotIn("evidence", wrapped.parsed_data)
        self.assertNotIn("storage_version", wrapped.parsed_data)
        self.assertIsNone(direct.blocking_reasons)
        self.assertEqual(wrapped.model_dump(mode="json")["blocking_reasons"], [{"code": "missing_field", "paths": ["city"]}])
        self.assertEqual(ServiceRequestResponse.model_validate(wrapped), wrapped)
        self.assertEqual(ServiceRequestListResponse(items=[wrapped], total=1, page=1, size=20).items[0], wrapped)
        with self.assertRaises(ValidationError):
            self.response(wrapped.parsed_data)

    def test_only_current_compatible_status_exposes_reasons(self):
        for overrides in (
            {"status": "parsing"}, {"status": "new"}, {"status": "processing_error"}, {"status": "cancelled"},
            {"status": "parsed"}, {"revision": 2}, {"validated_revision": 2}, {"validated_revision": None},
        ):
            with self.subTest(overrides=overrides):
                self.assertIsNone(self.response(stored(), **overrides).blocking_reasons)
        ready = self.response(stored(ready=True), status="parsed")
        self.assertIsNone(ready.parsed_data)
        self.assertEqual(ready.blocking_reasons, [])

    def test_unrecognized_or_corrupted_storage_does_not_fall_back_to_flat_mock(self):
        for data in (
            {"storage_version": 2, "city": "Учебноград"}, {"storage_version": True, "city": "Учебноград"},
            {"nlp_result": None, "city": "Учебноград"}, {"readiness": {}, "city": "Учебноград"},
            {**stored(), "nlp_result": {}}, stored(private_extraction(2)),
            {**stored(), "readiness": {"checked_revision": 1, "ready": False, "blocking_reasons": [
                {"code": "missing_field", "paths": [PRIVATE_DETAIL]},
            ]}},
        ):
            with self.subTest(keys=tuple(data)):
                with self.assertRaises(ValidationError):
                    self.response(data)


class RequestExtractionTest(IsolatedAsyncioTestCase):
    async def test_unusable_text_skips_even_provider_construction(self):
        settings = NLPSettings(_env_file=None, NLP_PROVIDER="gigachat")
        with patch("services.request_extraction.create_nlp_adapter") as factory:
            for value in (None, " \n\t", "?!", SENSITIVE_TEXT):
                with self.subTest(value=value):
                    self.assertIsNone(await extract_request_nlp(value, revision=1, settings=settings))
        factory.assert_not_called()

    async def test_adapter_result_is_rechecked_against_prepared_text_and_expected_metadata(self):
        settings = NLPSettings(_env_file=None, NLP_PROVIDER="mock")
        for invalid in (
            result(2), result(provider="gigachat"),
            result(fields={"city": "Учебноград"}, evidence={"city": "Чужая цитата"}),
            result(fields={"city": "Учебноград"}, evidence={"city": "[СКРЫТО]"}),
            result(fields={"vehicle_vin": "synthetic"}, evidence={"vehicle_vin": "ДТП"}),
        ):
            @asynccontextmanager
            async def factory(_settings):
                yield Mock(extract=AsyncMock(return_value=invalid))

            with patch("services.request_extraction.create_nlp_adapter", factory):
                with self.assertRaises(NLPInvalidResult):
                    await extract_request_nlp(f"{SAFE_TEXT}; {SENSITIVE_TEXT}", revision=1, settings=settings)


@skipUnless(fixtures.DATABASE_URL, "Set LAT_PROCESSING_TEST_DATABASE_URL for isolated PostgreSQL tests")
class RequestParsePostgresTest(fixtures.RequestProcessingPostgresFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch.object(fixtures.database, "async_session", self.sessions))
        settings = NLPSettings(_env_file=None, NLP_PROVIDER="mock")
        self.enterContext(patch("routers.requests.settings", settings))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fixtures.app), base_url="http://synthetic",
        ))

    async def create(self, **payload):
        response = await self.client.post(API, json={"source_channel": "api", **payload})
        self.assertEqual(response.status_code, 201, response.text)
        return uuid.UUID(response.json()["id"])

    async def parse(self, request_id, status=200):
        response = await asyncio.wait_for(self.client.post(f"{API}/{request_id}/parse"), timeout=5)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    async def get(self, request_id):
        response = await self.client.get(f"{API}/{request_id}")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def adapter(self, extract):
        @asynccontextmanager
        async def factory(_settings):
            yield Mock(extract=extract)

        return patch("services.request_extraction.create_nlp_adapter", factory)

    def assert_finished(self, fields, revision=1):
        self.assertEqual(fields["revision"], revision)
        self.assertEqual(fields["validated_revision"], revision)
        self.assertIsNone(fields["processing_error"])
        for name in ("attempt_id", "attempt_started_at", "attempt_expires_at"):
            self.assertIsNone(fields[name])

    async def test_structured_request_without_extraction_is_ready_and_reparse_is_stable(self):
        with patch("services.request_extraction.create_nlp_adapter") as factory:
            for raw_text in (None, " \t ", SENSITIVE_TEXT):
                with self.subTest(raw_text=raw_text):
                    request_id = await self.create(**ready_fields(raw_text=raw_text))
                    for _ in range(2):
                        parsed = await self.parse(request_id)
                        self.assertEqual(parsed["status"], "parsed")
                        self.assertEqual(parsed["service_type"], "towing")
                        self.assertEqual(parsed["revision"], 1)
                        self.assertEqual(parsed["validated_revision"], 1)
                        self.assertEqual(parsed["equipment_requirements"], [])
                        self.assertEqual(parsed["execution_conditions"]["wheels_locked"], False)
                        self.assertEqual(parsed["blocking_reasons"], [])
                        self.assertEqual(parsed["missing_fields"], [])
                        self.assertIsNone(parsed["parsed_data"])
                        self.assertIsNone(parsed["ai_confidence_score"])
                    fields, history = await self.snapshot(request_id)
                    self.assert_finished(fields)
                    self.assertEqual(fields["raw_text"], raw_text)
                    self.assertEqual(fields["parsed_data"], stored(ready=True))
                    self.assertEqual(fields["conflicts"], [])
                    self.assertEqual([item[3] for item in history], [
                        "request_created", "processing_started", "validation_passed", "processing_started", "validation_passed",
                    ])
        factory.assert_not_called()

    async def test_without_text_old_nlp_facts_are_removed_from_the_structured_snapshot(self):
        request_id = await self.create(**ready_fields())
        fields, _ = await self.snapshot(request_id)
        await self.adjust_attempt(
            request_id, issue_type="accident", execution_conditions={**fields["execution_conditions"], "details": "Старый факт"},
            field_sources={**fields["field_sources"],
                           "issue_type": {"source": "nlp", "revision": 1, "parsed_field": "issue_type"},
                           "execution_conditions.details": {"source": "nlp", "revision": 1,
                                                            "evidence_path": "execution_conditions.details"}},
        )
        with patch("services.request_extraction.create_nlp_adapter") as factory:
            parsed = await self.parse(request_id)
        factory.assert_not_called()
        self.assertEqual(parsed["status"], "parsed")
        fields, _ = await self.snapshot(request_id)
        self.assertIsNone(fields["issue_type"])
        self.assertNotIn("details", fields["execution_conditions"])
        self.assertNotIn("issue_type", fields["field_sources"])
        self.assertIsNone(fields["parsed_data"]["nlp_result"])

    async def test_complete_request_with_mock_text_keeps_evidence_in_storage_only(self):
        request_id = await self.create(**ready_fields(raw_text=SAFE_TEXT, vehicle_vin="synthetic-vin"))
        parsed = await self.parse(request_id)
        self.assertEqual(parsed["status"], "parsed")
        self.assertEqual(parsed["parsed_data"]["provider"], "mock")
        self.assertEqual(parsed["issue_type"], "accident")
        self.assertNotIn("evidence", parsed["parsed_data"])
        self.assertEqual((await self.get(request_id))["parsed_data"], parsed["parsed_data"])
        fields, _ = await self.snapshot(request_id)
        self.assert_finished(fields)
        self.assertEqual(fields["raw_text"], SAFE_TEXT)
        self.assertEqual(fields["vehicle_vin"], "synthetic-vin")
        self.assertEqual(fields["parsed_data"]["nlp_result"]["evidence"]["issue_type"], "ДТП")
        self.assertEqual(fields["field_sources"]["issue_type"], {
            "source": "nlp", "revision": 1, "evidence_path": "issue_type",
        })

    async def test_accident_without_required_data_is_needs_clarification_and_patch_invalidates(self):
        request_id = await self.create(raw_text="После ДТП нужен эвакуатор. Колёса заблокированы.")
        for _ in range(2):
            parsed = await self.parse(request_id)
            self.assertEqual(parsed["status"], "needs_clarification")
            self.assertEqual(parsed["validated_revision"], 1)
            self.assertEqual(parsed["missing_fields"], [
                "city", "destination_location", "equipment_requirements", "execution_conditions.access_restricted",
                "pickup_location", "vehicle_category",
            ])
            self.assertTrue(parsed["blocking_reasons"])
        updated = await self.client.patch(f"{API}/{request_id}", json={"city": "Учебноград", "expected_revision": 1})
        self.assertEqual(updated.status_code, 200)
        after = updated.json()
        self.assertEqual((after["status"], after["revision"]), ("new", 2))
        self.assertIsNone(after["parsed_data"])
        self.assertIsNone(after["blocking_reasons"])
        self.assertIsNone(after["validated_revision"])

    async def test_unknown_and_out_of_profile_services_are_not_processing_errors(self):
        for service, missing, reason in (
            ("Учебный подвоз", ["service_type"], "unknown_service"),
            ("jump_start", [], "unsupported_dispatch_profile"),
        ):
            with self.subTest(service=service):
                request_id = await self.create(service_type=service)
                for _ in range(2):
                    parsed = await self.parse(request_id)
                    self.assertEqual(parsed["status"], "needs_clarification")
                    self.assertEqual(parsed["missing_fields"], missing)
                    self.assertEqual(parsed["blocking_reasons"], [{"code": reason, "paths": ["service_type"]}])
                fields, _ = await self.snapshot(request_id)
                self.assert_finished(fields)
                if missing:
                    self.assertIsNone(fields["service_type"])
                    self.assertEqual(fields["field_sources"]["service_type"]["original_value"], service)
                    # The working projection is null, but the retained structured input was registrable.
                    patched = await self.client.patch(f"{API}/{request_id}", json={"city": "Учебноград"})
                    self.assertEqual(patched.status_code, 200)
                    self.assertIsNone(patched.json()["blocking_reasons"])

    async def test_blocking_and_nonblocking_conflicts_are_saved_separately_from_completeness(self):
        for text, structured, status, path in (
            ("Казань. После ДТП нужен эвакуатор.", {}, "needs_clarification", "city"),
            ("После ДТП нужен эвакуатор.", {"issue_type": "battery"}, "parsed", "issue_type"),
        ):
            with self.subTest(status=status):
                request_id = await self.create(**ready_fields(raw_text=text, **structured))
                parsed = await self.parse(request_id)
                self.assertEqual(parsed["status"], status)
                self.assertEqual(parsed["missing_fields"], [])
                fields, _ = await self.snapshot(request_id)
                self.assert_finished(fields)
                self.assertEqual(fields["conflicts"][0]["field"], path)
                expected = [{"code": "blocking_conflict", "paths": [path]}] if status == "needs_clarification" else []
                self.assertEqual(parsed["blocking_reasons"], expected)

    async def test_rejected_model_has_persisted_reason_without_missing_fields_or_conflicts(self):
        request_id = await self.create(**ready_fields(raw_text="Учебная модель X5", vehicle_brand="Toyota"))
        extracted = result(fields={"vehicle_model": "X5"}, evidence={"vehicle_model": "X5"})
        with self.adapter(AsyncMock(return_value=extracted)):
            parsed = await self.parse(request_id)
        self.assertEqual(parsed["status"], "needs_clarification")
        self.assertIsNone(parsed["vehicle_model"])
        self.assertEqual(parsed["missing_fields"], [])
        fields, _ = await self.snapshot(request_id)
        self.assertEqual(fields["conflicts"], [])
        self.assertEqual(parsed["blocking_reasons"], [{"code": "rejected_nlp_fact", "paths": ["vehicle_model"]}])

    async def test_reparse_removes_old_scalar_and_leaf_but_preserves_explicit_null_false_and_array(self):
        conditions = {"wheels_locked": None, "access_restricted": False}
        request_id = await self.create(**ready_fields(raw_text="ДТП. Учебные ворота.", execution_conditions=conditions))
        extraction = result(
            fields={"issue_type": "ДТП", "execution_conditions": {"details": "Учебные ворота"}}, score=0.7,
            evidence={"issue_type": "ДТП", "execution_conditions.details": "Учебные ворота"},
        )
        extract = AsyncMock(side_effect=[extraction, result()])
        with self.adapter(extract):
            first = await self.parse(request_id)
            self.assertEqual(first["execution_conditions"]["details"], "Учебные ворота")
            self.assertEqual(first["issue_type"], "accident")
            fields, _ = await self.snapshot(request_id)
            self.assertEqual(fields["parsed_data"]["nlp_result"]["fields"]["issue_type"], "ДТП")
            self.assertEqual(fields["ai_confidence_score"], 0.7)
            second = await self.parse(request_id)
        self.assertIsNone(second["issue_type"])
        self.assertIsNone(second["ai_confidence_score"])
        fields, _ = await self.snapshot(request_id)
        self.assertEqual(fields["execution_conditions"], conditions)
        self.assertEqual(fields["equipment_requirements"], [])
        self.assertTrue(fields["field_sources"]["execution_conditions.wheels_locked"]["cleared"])
        self.assertNotIn("execution_conditions.details", fields["field_sources"])
        async with self.sessions() as db:
            model = fixtures.ServiceRequest
            self.assertEqual(await db.scalar(select(model.id).where(model.id == request_id, model.issue_type.is_(None))),
                             request_id)

    async def test_gigachat_mock_transport_never_receives_card_data_and_closes(self):
        raw_text = f"{SAFE_TEXT}; {SENSITIVE_TEXT}"
        request_id = await self.create(**ready_fields(raw_text=raw_text, client_name="Имя структурированного контакта"))
        settings = NLPSettings(_env_file=None, NLP_PROVIDER="gigachat", GIGACHAT_AUTH_KEY="synthetic_key")
        calls = []

        async def handle(request):
            calls.append(request.url.path)
            if request.url.path.endswith("/oauth"):
                return httpx.Response(200, json={"access_token": "synthetic_access", "expires_at": int(time.time()) + 80})
            payload = json.loads(request.content)
            self.assertNotIn("Имя структурированного контакта", json.dumps(payload, ensure_ascii=False))
            prepared = payload["messages"][1]["content"]
            self.assertIn("[СКРЫТО]", prepared)
            self.assertNotIn("test-contact", prepared)
            self.assertNotIn("Учебная 77", prepared)
            self.assertNotIn("Учебный проезд", prepared)
            content = {"fields": {"issue_type": {"value": "accident", "evidence": "ДТП"}}}
            return httpx.Response(200, json={"choices": [{
                "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(content)},
            }]})

        class RecordingTransport(httpx.MockTransport):
            closed = False

            async def aclose(self):
                self.closed = True
                await super().aclose()

        transport = RecordingTransport(handle)
        with (patch("routers.requests.settings", settings),
              patch("services.request_extraction.create_nlp_adapter", side_effect=lambda cfg: create_nlp_adapter(cfg, transport=transport))):
            parsed = await self.parse(request_id)
        self.assertTrue(transport.closed)
        self.assertEqual(calls, ["/api/v2/oauth", "/v1/chat/completions"])
        self.assertEqual(parsed["parsed_data"]["provider"], "gigachat")
        self.assertEqual(parsed["raw_text"], raw_text)
        self.assertEqual(parsed["status"], "parsed")

    async def test_nlp_errors_commit_safe_diagnostics_before_http_response_and_permit_retry(self):
        for error_cls, code, http_status in (
            (NLPTimeout, "provider_timeout", 503), (NLPProviderUnavailable, "provider_unavailable", 503),
            (NLPInvalidResult, "invalid_nlp_result", 502), (NLPConfigurationError, "nlp_configuration_error", 503),
        ):
            with self.subTest(error=code):
                request_id = await self.create(**ready_fields(raw_text=SAFE_TEXT))
                error = error_cls()
                error.args = (PRIVATE_DETAIL,)
                extract = AsyncMock(side_effect=error)
                with self.adapter(extract):
                    response = await self.parse(request_id, http_status)
                self.assertEqual(response, {"detail": code})
                extract.assert_awaited_once()
                fields, history = await self.snapshot(request_id)
                self.assertEqual(fields["status"], fixtures.RequestStatus.PROCESSING_ERROR)
                self.assertEqual(fields["processing_error"], {
                    "code": code, "stage": "extraction", "retryable": code != "nlp_configuration_error",
                })
                self.assertEqual(history[-1][3], code)
                self.assertIsNone(fields["attempt_id"])
                self.assertIsNone(fields["validated_revision"])
                self.assertIsNone((await self.get(request_id))["blocking_reasons"])
                self.assertEqual((await self.parse(request_id))["status"], "parsed")
                fields, _ = await self.snapshot(request_id)
                self.assert_finished(fields)

    async def test_invalid_gigachat_settings_are_persisted_without_network_or_fallback(self):
        request_id = await self.create(raw_text=SAFE_TEXT)
        settings = NLPSettings(_env_file=None, NLP_PROVIDER="gigachat", GIGACHAT_TIMEOUT_SECONDS=-5)
        with patch("routers.requests.settings", settings):
            self.assertEqual(await self.parse(request_id, 503), {"detail": "nlp_configuration_error"})
        fields, _ = await self.snapshot(request_id)
        self.assertEqual(fields["processing_error"]["code"], "nlp_configuration_error")

    async def test_known_pipeline_validation_failure_is_distinct_from_provider_failure(self):
        request_id = await self.create(**ready_fields(raw_text=SAFE_TEXT))
        original, _ = await self.snapshot(request_id)
        with patch("services.request_processing.validate_request_readiness",
                   side_effect=ReadinessRevisionMismatch(PRIVATE_DETAIL)):
            response = await self.parse(request_id, 502)
        self.assertEqual(response, {"detail": "result_validation_error"})
        fields, history = await self.snapshot(request_id)
        self.assertEqual(fields["service_type"], original["service_type"])
        self.assertEqual(fields["field_sources"], original["field_sources"])
        self.assertIsNone(fields["validated_revision"])
        self.assertEqual(fields["processing_error"], {"code": "result_validation_error", "stage": "validation", "retryable": False})
        self.assertEqual(history[-1][3], "result_validation_error")

    async def test_result_types_latitude_and_varchar_width_are_checked_before_writing(self):
        for bad in (
            {"vehicle_model": "x" * 101}, {"vehicle_year": 2**31}, {"location_lat": float("inf")},
            {"equipment_requirements": [False]}, {"execution_conditions": {"wheels_locked": 0}},
            {"vehicle_model": "synthetic\x00"},
        ):
            with self.subTest(fields=tuple(bad)):
                request_id = await self.create(**ready_fields())

                def tamper(*args, **kwargs):
                    merged = merge_request_fields(*args, **kwargs)
                    return replace(merged, values={**merged.values, **bad})

                with patch("services.request_processing.merge_request_fields", side_effect=tamper):
                    self.assertEqual(await self.parse(request_id, 502), {"detail": "result_validation_error"})
                fields, history = await self.snapshot(request_id)
                self.assertEqual(fields["service_type"], "Эвакуация ТС")
                self.assertIsNone(fields["parsed_data"])
                self.assertIsNone(fields["validated_revision"])
                self.assertEqual([item[3] for item in history], [
                    "request_created", "processing_started", "result_validation_error",
                ])

    async def test_storage_or_commit_failures_never_return_success_or_claim_provider_error(self):
        request_id = await self.create(**ready_fields(raw_text=SAFE_TEXT))
        original, history = await self.snapshot(request_id)
        unavailable = Mock()
        unavailable.begin.side_effect = ConnectionRefusedError(PRIVATE_DETAIL)
        with patch.object(fixtures.database, "async_session", unavailable):
            self.assertEqual(await self.parse(request_id, 503), {"detail": "storage_unavailable"})
        self.assertEqual(await self.snapshot(request_id), (original, history))

        for reason, error in (("validation_passed", None), ("provider_timeout", NLPTimeout())):
            with self.subTest(reason=reason):
                request_id = await self.create(**ready_fields(raw_text=SAFE_TEXT))
                original, _ = await self.snapshot(request_id)
                fault = self.adapter(AsyncMock(side_effect=error)) if error else patch("routers.requests.settings", NLPSettings(_env_file=None, NLP_PROVIDER="mock"))
                async with self.commit_failure(request_id, reason):
                    with fault:
                        self.assertEqual(await self.parse(request_id, 503), {"detail": "storage_unavailable"})
                fields, events = await self.snapshot(request_id)
                self.assertEqual(fields["status"], fixtures.RequestStatus.PARSING)
                self.assertIsNotNone(fields["attempt_id"])
                for path in ("service_type", "field_sources", "parsed_data", "validated_revision", "processing_error", "issue_type"):
                    self.assertEqual(fields[path], original[path])
                self.assertEqual([event[3] for event in events], ["request_created", "processing_started"])

    async def test_missing_and_nonparseable_requests_and_corrupt_attempts_return_safe_codes(self):
        self.assertEqual(await self.parse(uuid.uuid4(), 404), {"detail": "request_not_found"})
        for status, expected in (
            (fixtures.RequestStatus.CANCELLED, "request_not_parseable"),
            (fixtures.RequestStatus.ASSIGNED, "request_not_parseable"),
            (fixtures.RequestStatus.PARSING, "attempt_metadata_invalid"),
        ):
            with self.subTest(status=status):
                request_id = await self.create_request(status)
                self.assertEqual(await self.parse(request_id, 409), {"detail": expected})

    @asynccontextmanager
    async def paused_parse(self, request_id, *, late_error=None):
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def extract(_text, revision):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await release.wait()
                if late_error is not None:
                    raise late_error
            return result(revision)

        with self.adapter(extract):
            task = asyncio.create_task(self.client.post(f"{API}/{request_id}/parse"))
            try:
                await asyncio.wait_for(started.wait(), 5)
                yield task
            finally:
                release.set()
                if not task.cancelled():
                    await asyncio.wait_for(task, 5)

    async def test_parallel_parse_sees_active_attempt_and_old_diagnostics_are_hidden(self):
        request_id = await self.create(**ready_fields(raw_text="Казань. Нужен эвакуатор."))
        clarified = await self.parse(request_id)
        self.assertTrue(clarified["blocking_reasons"])
        async with self.paused_parse(request_id) as pending:
            observed = await self.get(request_id)
            self.assertEqual(observed["status"], "parsing")
            self.assertIsNone(observed["blocking_reasons"])
            self.assertIsNotNone(observed["parsed_data"])
            original, _ = await self.snapshot(request_id)
            # This completes while the simulated provider is still blocked on its event.
            self.assertEqual(await self.parse(request_id, 409), {"detail": "attempt_in_progress"})
            self.assertEqual((await self.snapshot(request_id))[0]["attempt_id"], original["attempt_id"])
        self.assertEqual(pending.result().json()["status"], "parsed")
        _, events = await self.snapshot(request_id)
        self.assertEqual([event[3] for event in events], [
            "request_created", "processing_started", "clarification_required", "processing_started", "validation_passed",
        ])

    async def test_cancellation_while_provider_is_waiting_rejects_both_late_outcomes(self):
        for late_error in (None, NLPTimeout()):
            with self.subTest(late_error=type(late_error).__name__):
                request_id = await self.create(**ready_fields(raw_text=SAFE_TEXT))
                async with self.paused_parse(request_id, late_error=late_error) as pending:
                    cancelled = await asyncio.wait_for(self.client.delete(f"{API}/{request_id}"), 5)
                    self.assertEqual(cancelled.status_code, 200)
                    self.assertEqual(cancelled.json()["status"], "cancelled")
                    self.assertIsNone(cancelled.json()["blocking_reasons"])
                    snapshot = await self.snapshot(request_id)
                self.assertEqual(pending.result().status_code, 409)
                self.assertEqual(pending.result().json(), {"detail": "attempt_not_current"})
                self.assertEqual(await self.snapshot(request_id), snapshot)

    async def test_expired_attempt_can_be_replaced_and_both_late_outcomes_are_ignored(self):
        for late_error in (None, NLPProviderUnavailable()):
            with self.subTest(late_error=type(late_error).__name__):
                request_id = await self.create(**ready_fields(raw_text=SAFE_TEXT))
                async with self.paused_parse(request_id, late_error=late_error) as pending:
                    await asyncio.wait_for(self.expire(request_id), 5)
                    replaced = await self.parse(request_id)
                    self.assertEqual(replaced["status"], "parsed")
                    snapshot = await self.snapshot(request_id)
                self.assertEqual(pending.result().status_code, 409)
                self.assertEqual(pending.result().json(), {"detail": "attempt_not_current"})
                self.assertEqual(await self.snapshot(request_id), snapshot)
                _, events = snapshot
                self.assertEqual([event[3] for event in events], [
                    "request_created", "processing_started", "attempt_expired", "processing_started", "validation_passed",
                ])

    async def test_async_task_cancellation_leaves_the_attempt_recoverable(self):
        request_id = await self.create(**ready_fields(raw_text=SAFE_TEXT))
        async with self.paused_parse(request_id) as pending:
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        fields, events = await self.snapshot(request_id)
        self.assertEqual(fields["status"], fixtures.RequestStatus.PARSING)
        self.assertIsNone(fields["processing_error"])
        self.assertEqual(len(events), 2)
        await self.expire(request_id)
        self.assertEqual((await self.parse(request_id))["status"], "parsed")

    async def test_get_list_and_openapi_handle_the_three_storage_formats(self):
        revision = 4
        legacy_raw = {"city": "Учебноград", "additional_services": ["taxi"]}
        nlp = private_extraction(revision)
        old_id = await self.create_request(fixtures.RequestStatus.PARSED, parsed_data=legacy_raw)
        v1_id = await self.create_request(fixtures.RequestStatus.PARSED, parsed_data=nlp.model_dump(mode="json", exclude_unset=True))
        wrapped_id = await self.create_request(
            fixtures.RequestStatus.NEEDS_CLARIFICATION, validated_revision=revision, parsed_data=stored(nlp, revision=revision),
        )
        public = {str(key): await self.get(key) for key in (old_id, v1_id, wrapped_id)}
        self.assertEqual(public[str(old_id)]["parsed_data"], legacy_raw)
        self.assertEqual(public[str(v1_id)]["parsed_data"], public[str(wrapped_id)]["parsed_data"])
        for key in (v1_id, wrapped_id):
            projected = public[str(key)]["parsed_data"]
            self.assertNotIn("evidence", projected)
            self.assertEqual(projected["fields"], {"city": "Учебноград"})
            self.assertNotIn("storage_version", projected)
        self.assertIsNone(public[str(v1_id)]["blocking_reasons"])
        self.assertEqual(public[str(wrapped_id)]["blocking_reasons"], [{"code": "missing_field", "paths": ["city"]}])
        listed = await self.client.get(API, params={"size": 100})
        self.assertEqual(listed.status_code, 200)
        indexed = {item["id"]: item for item in listed.json()["items"]}
        for key, response in public.items():
            self.assertEqual(indexed[key]["parsed_data"], response["parsed_data"])
            self.assertEqual(indexed[key]["blocking_reasons"], response["blocking_reasons"])
        openapi = (await self.client.get("/openapi.json")).json()
        properties = openapi["components"]["schemas"]["ServiceRequestResponse"]["properties"]
        self.assertIn("blocking_reasons", properties)
        self.assertIn("BlockingReason", openapi["components"]["schemas"])
        self.assertIn("502", openapi["paths"][f"{API}/{{request_id}}/parse"]["post"]["responses"])

    async def test_corrupted_storage_is_a_safe_http_error_without_a_payload_in_logs(self):
        request_id = await self.create_request(parsed_data={"storage_version": 99, "private": PRIVATE_DETAIL})
        with self.assertLogs("main", level="ERROR") as logs:
            response = await self.client.get(f"{API}/{request_id}")
            listing = await self.client.get(API)
        for invalid in (response, listing):
            self.assertEqual(invalid.status_code, 500)
            self.assertEqual(invalid.json(), {"detail": "invalid_response"})
        self.assertNotIn(PRIVATE_DETAIL, " ".join(logs.output))
        # Keep later list checks in this same temporary database usable.
        await self.adjust_attempt(request_id, parsed_data=None)

    async def test_assign_rejects_an_edited_revision_until_it_is_validated(self):
        request_id = await self.create(**ready_fields())

        async def cleanup():
            async with self.sessions.begin() as db:
                await db.execute(delete(Assignment).where(Assignment.request_id == request_id))
                await db.execute(delete(Recommendation).where(Recommendation.request_id == request_id))
            await self.remove_http_regression_request(request_id)

        self.addAsyncCleanup(cleanup)
        checked = await self.parse(request_id)
        self.assertEqual((checked["status"], checked["revision"], checked["validated_revision"]), ("parsed", 1, 1))
        updated = await self.client.patch(f"{API}/{request_id}", json={
            "destination_address": "Учебный бокс Север", "expected_revision": 1,
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        revised = updated.json()
        self.assertEqual((revised["status"], revised["revision"], revised["validated_revision"]), ("new", 2, None))

        table = fixtures.ServiceRequest.__table__
        async with self.sessions() as db:
            before_fields = (await db.execute(select(table).where(table.c.id == request_id))).mappings().one()
        before = await self.snapshot(request_id)
        with patch("services.assignment_service.select_candidates", new_callable=AsyncMock) as select_candidates:
            assigned = await self.client.post(f"{API}/{request_id}/assign")
        self.assertEqual(assigned.status_code, 409)
        self.assertEqual(assigned.json(), {"detail": "request_not_ready"})
        select_candidates.assert_not_awaited()
        self.assertEqual(await self.snapshot(request_id), before)

        async with self.sessions() as db:
            after_fields = (await db.execute(select(table).where(table.c.id == request_id))).mappings().one()
            self.assertEqual(after_fields, before_fields)
            self.assertEqual((after_fields["revision"], after_fields["validated_revision"]), (2, None))
            assignments = select(Assignment.id).where(Assignment.request_id == request_id)
            related = (
                ("recommendations", select(Recommendation.id).where(Recommendation.request_id == request_id)),
                ("assignments", assignments),
                ("attempts", select(AssignmentAttempt.id).where(AssignmentAttempt.assignment_id.in_(assignments))),
            )
            for name, query in related:
                with self.subTest(table=name):
                    self.assertEqual((await db.scalars(query)).all(), [])

    async def remove_http_regression_request(self, request_id):
        async with self.sessions.begin() as db:
            await db.execute(delete(fixtures.RequestStatusHistory).where(
                fixtures.RequestStatusHistory.request_id == request_id,
            ))
            await db.execute(delete(fixtures.ServiceRequest).where(fixtures.ServiceRequest.id == request_id))

    async def create_http_regression_request(self, **payload):
        response = await self.client.post(API, json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        request_id = uuid.UUID(body["id"])
        self.addAsyncCleanup(self.remove_http_regression_request, request_id)
        self.assertEqual(body["status"], "new")
        self.assertEqual(body["revision"], 1)
        self.assertIsNone(body["validated_revision"])
        return request_id, body

    async def persisted_http_state(self):
        requests = fixtures.ServiceRequest.__table__
        history = fixtures.RequestStatusHistory.__table__
        async with self.sessions() as db:
            rows = (await db.execute(select(requests).order_by(requests.c.id))).mappings()
            events = (await db.execute(
                select(history).order_by(history.c.request_id, history.c.sequence),
            )).mappings()
            return {row["id"]: dict(row) for row in rows}, [dict(event) for event in events]

    async def checked_stats_summary(self):
        response = await self.client.get(f"{API}/stats/summary")
        self.assertEqual(response.status_code, 200, response.text)
        stats = response.json()
        self.assertIs(type(stats["total_requests"]), int)
        for key in ("by_status", "by_priority"):
            self.assertIsInstance(stats[key], dict)
            for count in stats[key].values():
                self.assertIs(type(count), int)
                self.assertGreater(count, 0)
            self.assertEqual(sum(stats[key].values()), stats["total_requests"])
        requests = fixtures.ServiceRequest.__table__
        async with self.sessions() as db:
            total = await db.scalar(select(func.count()).select_from(requests))
            statuses = await db.execute(select(requests.c.status, func.count()).group_by(requests.c.status))
            priorities = await db.execute(select(requests.c.priority, func.count()).group_by(requests.c.priority))
            self.assertEqual(stats, {
                "total_requests": total,
                "by_status": {status.value: count for status, count in statuses},
                "by_priority": {priority.value: count for priority, count in priorities},
            })
        return stats

    async def test_stats_summary_matches_persisted_requests(self):
        initial = await self.checked_stats_summary()
        cancel_id, _ = await self.create_http_regression_request(**ready_fields(priority="high"))
        parsed_id, _ = await self.create_http_regression_request(**ready_fields(priority="medium"))
        incomplete = ready_fields(priority="high")
        del incomplete["destination_address"]
        incomplete_id, _ = await self.create_http_regression_request(**incomplete)
        self.assertEqual((await self.parse(parsed_id))["status"], "parsed")
        self.assertEqual((await self.parse(incomplete_id))["status"], "needs_clarification")

        expected_priorities = dict(Counter(initial["by_priority"]) + Counter({"high": 2, "medium": 1}))
        before = await self.checked_stats_summary()
        self.assertEqual(before, {
            "total_requests": initial["total_requests"] + 3,
            "by_status": dict(Counter(initial["by_status"]) + Counter(("new", "parsed", "needs_clarification"))),
            "by_priority": expected_priorities,
        })

        cancelled = await self.client.delete(f"{API}/{cancel_id}")
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        self.assertEqual(cancelled.json()["id"], str(cancel_id))
        self.assertEqual(cancelled.json()["status"], "cancelled")
        self.assertEqual(await self.checked_stats_summary(), {
            "total_requests": before["total_requests"],
            "by_status": dict(Counter(initial["by_status"]) + Counter(("cancelled", "parsed", "needs_clarification"))),
            "by_priority": expected_priorities,
        })
        rows, events = await self.persisted_http_state()
        row = rows[cancel_id]
        self.assertEqual(row["status"], fixtures.RequestStatus.CANCELLED)
        self.assertEqual(row["priority"].value, "high")
        history = [event for event in events if event["request_id"] == cancel_id]
        self.assertEqual(len(history), 2)
        self.assertEqual(
            [(e["sequence"], e["from_status"], e["to_status"], e["reason_code"], e["revision"]) for e in history],
            [(1, None, "new", "request_created", 1), (2, "new", "cancelled", "request_cancelled", 1)],
        )

    async def test_duplicate_external_id_returns_conflict_without_mutation(self):
        external_id = f"ms184b-{uuid.uuid4()}"
        payload = ready_fields(external_id=external_id)
        request_id, created = await self.create_http_regression_request(**payload)
        self.assertEqual(created["external_id"], external_id)
        public = await self.get(request_id)
        rows, events = await self.persisted_http_state()
        self.assertEqual([row["id"] for row in rows.values() if row["external_id"] == external_id], [request_id])
        self.assertEqual(rows[request_id]["destination_address"], payload["destination_address"])
        history = [event for event in events if event["request_id"] == request_id]
        self.assertEqual(len(history), 1)
        self.assertEqual(
            (history[0]["sequence"], history[0]["from_status"], history[0]["to_status"],
             history[0]["reason_code"], history[0]["revision"], history[0]["actor_type"]),
            (1, None, "new", "request_created", 1, "system"),
        )

        duplicate = await self.client.post(API, json={**payload, "destination_address": "Учебный бокс Север"})
        self.assertEqual(duplicate.status_code, 409, duplicate.text)
        self.assertEqual(duplicate.json(), {"detail": "external_id_conflict"})
        self.assertEqual(await self.persisted_http_state(), (rows, events))
        self.assertEqual(await self.get(request_id), public)

    async def test_invalid_create_returns_422_without_persistence(self):
        await self.create_http_regression_request(**ready_fields())
        before = await self.persisted_http_state()
        stats = await self.checked_stats_summary()

        invalid = await self.client.post(API, json={"source_channel": "api"})
        self.assertEqual(invalid.status_code, 422, invalid.text)
        detail = invalid.json()["detail"]
        self.assertIsInstance(detail, list)
        self.assertTrue(detail)
        for diagnostic in detail:
            self.assertIsInstance(diagnostic, dict)
            self.assertEqual(set(diagnostic), {"type", "loc", "msg"})
            self.assertIsInstance(diagnostic["type"], str)
            self.assertIsInstance(diagnostic["loc"], list)
            self.assertIsInstance(diagnostic["msg"], str)
        self.assertEqual(await self.persisted_http_state(), before)
        self.assertEqual(await self.checked_stats_summary(), stats)

    async def test_stale_revision_patch_returns_conflict_without_mutation(self):
        payload = ready_fields()
        destination = payload.pop("destination_address")
        request_id, created = await self.create_http_regression_request(**payload)
        incomplete = await self.parse(request_id)
        old_revision = incomplete["revision"]
        self.assertEqual(old_revision, created["revision"])
        self.assertEqual(incomplete["status"], "needs_clarification")
        self.assertEqual(incomplete["validated_revision"], old_revision)
        self.assertEqual(incomplete["missing_fields"], ["destination_location"])
        self.assertEqual(incomplete["blocking_reasons"], [{
            "code": "missing_field", "paths": ["destination_address", "destination_lat", "destination_lon"],
        }])

        path = f"{API}/{request_id}"
        patched = await self.client.patch(path, json={
            "expected_revision": old_revision, "destination_address": destination,
        })
        self.assertEqual(patched.status_code, 200, patched.text)
        updated = patched.json()
        self.assertEqual(updated["status"], "new")
        self.assertEqual(updated["revision"], old_revision + 1)
        self.assertEqual(updated["destination_address"], destination)
        for key in ("validated_revision", "parsed_data", "missing_fields", "blocking_reasons"):
            self.assertIsNone(updated[key], key)

        parsed = await self.parse(request_id)
        revision = updated["revision"]
        self.assertEqual(parsed["status"], "parsed")
        self.assertEqual(parsed["revision"], revision)
        self.assertEqual(parsed["validated_revision"], revision)
        self.assertEqual(parsed["missing_fields"], [])
        self.assertEqual(parsed["blocking_reasons"], [])
        public = await self.get(request_id)
        self.assertEqual(public, parsed)
        rows, events = await self.persisted_http_state()
        row = rows[request_id]
        self.assertEqual(row["parsed_data"], stored(revision=revision, ready=True))
        self.assertIsNone(row["assigned_contractor_id"])
        history = [event for event in events if event["request_id"] == request_id]
        self.assertEqual(
            [(e["sequence"], e["revision"], e["reason_code"]) for e in history],
            [(1, old_revision, "request_created"), (2, old_revision, "processing_started"),
             (3, old_revision, "clarification_required"), (4, revision, "input_updated"),
             (5, revision, "processing_started"), (6, revision, "validation_passed")],
        )

        stale = await self.client.patch(path, json={
            "expected_revision": old_revision, "destination_address": "Учебный бокс Север",
        })
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json(), {"detail": "revision_conflict"})
        self.assertEqual(await self.get(request_id), public)
        self.assertEqual(await self.persisted_http_state(), (rows, events))
