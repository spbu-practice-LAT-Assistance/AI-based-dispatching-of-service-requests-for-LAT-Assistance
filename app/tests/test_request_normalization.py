import json
from copy import deepcopy
from pathlib import Path
from typing import get_args
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from nlp_config import NLPSettings
from schemas.nlp import NLPResult, ServiceType
from schemas.request import ServiceRequestCreate, ServiceRequestUpdate
from services.gigachat_prompt import ISSUE_TYPES
from services.mock_nlp import MockNLPAdapter, parse_request_text
from services.nlp import validate_nlp_result
from services.nlp_factory import create_nlp_adapter
from services.request_normalization import normalize_nlp_fields, normalize_request_fields


class RequestNormalizationTest(TestCase):
    def test_existing_canonical_codes(self):
        for field, codes in (("service_type", get_args(ServiceType)), ("issue_type", ISSUE_TYPES)):
            for code in codes:
                with self.subTest(field=field, code=code):
                    fields = {field: code}
                    result = normalize_request_fields(fields)
                    self.assertEqual(result.values, fields)
                    self.assertEqual(result.unmapped_paths, ())

    def test_known_service_names(self):
        for value, expected in (
            ("\t ЭВАКУАЦИЯ\u00a0  ТС\n", "towing"),
            ("Техническая\tпомощь", "roadside_assistance"),
            ("Прикурить автомобиль", "jump_start"),
            ("Вскрытие автомобиля", "vehicle_unlock"),
            ("Запуск двигателя", "engine_start"),
            ("WHEEL-CHANGE", "wheel_change"),
            ("прочие технические услуги", "other_technical"),
            (" JUMP_START ", "jump_start"),
        ):
            with self.subTest(value=value):
                result = normalize_request_fields({"service_type": value})
                self.assertEqual(result.original_values, {"service_type": value})
                self.assertEqual(result.values, {"service_type": expected})
                self.assertEqual(result.unmapped_paths, ())

    def test_known_issue_names(self):
        for value, expected in (
            ("ДТП", "accident"), ("СЕЛ\n АККУМУЛЯТОР", "battery"), ("Прокол колеса", "flat_tire"),
            ("Ключи остались в салоне", "lockout"), ("закончилось топливо", "fuel"),
            ("FLAT TIRE", "flat_tire"),
        ):
            with self.subTest(value=value):
                result = normalize_request_fields({"issue_type": value})
                self.assertEqual(result.values, {"issue_type": expected})
                self.assertEqual(result.unmapped_paths, ())

    def test_unknown_and_ambiguous_service_and_issue_values_are_kept(self):
        for service, issue in (
            ("  Подвоз  топлива ", "  Утечка  антифриза "),
            ("не нужен эвакуатор", "не ДТП"),
            ("эвакуатор или техпомощь", "ДТП или прокол"),
            ("00042", "towing"),
        ):
            with self.subTest(service=service, issue=issue):
                fields = {"service_type": service, "issue_type": issue}
                result = normalize_request_fields(fields)
                self.assertEqual(result.values, fields)
                self.assertEqual(result.unmapped_paths, ("issue_type", "service_type"))
                self.assertEqual(result.unsupported_paths, ())

    def test_service_and_issue_never_fill_each_other(self):
        for source, expected in (
            ({"issue_type": "сел аккумулятор"}, {"issue_type": "battery"}),
            ({"service_type": "замена колеса"}, {"service_type": "wheel_change"}),
            ({"service_type": "эвакуатор", "issue_type": "ДТП"}, {"service_type": "towing", "issue_type": "accident"}),
            ({"service_type": "прокол"}, {"service_type": "прокол"}),
        ):
            with self.subTest(source=source):
                self.assertEqual(normalize_request_fields(source).values, expected)

    def test_city_lookup_never_resolves_an_address_or_coordinates(self):
        for value, expected in ((" сПБ\t", "Санкт-Петербург"), (" НИЖНИЙ   НОВГОРОД\n", "Нижний Новгород")):
            with self.subTest(value=value):
                self.assertEqual(normalize_request_fields({"city": value}).values, {"city": expected})
        for city in ("Учебноград", "Москва, учебный проезд, 5"):
            with self.subTest(city=city):
                result = normalize_request_fields({"city": f" {city} "})
                self.assertEqual(result.values, {"city": city})
                self.assertEqual(result.unmapped_paths, ("city",))
        location = {"location_address": " Москва,   учебный проезд, 5 ", "location_lat": 0.0, "location_lon": 0.0}
        self.assertEqual(normalize_request_fields(location).values, {
            **location, "location_address": "Москва,   учебный проезд, 5",
        })

    def test_vehicle_names_use_local_spellings_without_assigning_category(self):
        fields = {"vehicle_model": " rav4 ", "vehicle_brand": " тОйОта ", "vehicle_year": 2020}
        result = normalize_request_fields(fields)
        self.assertEqual(result.values, {"vehicle_brand": "Toyota", "vehicle_model": "RAV4", "vehicle_year": 2020})
        self.assertEqual(result.unmapped_paths, ())

        fields = {"vehicle_brand": " ВАЗ ", "vehicle_model": " vEsta ", "vehicle_category": " passenger_car "}
        result = normalize_request_fields(fields)
        self.assertEqual(result.values, {
            "vehicle_brand": "ВАЗ", "vehicle_model": "vEsta", "vehicle_category": "passenger_car",
        })
        self.assertEqual(result.unmapped_paths, ("vehicle_brand", "vehicle_category", "vehicle_model"))
        self.assertEqual(normalize_request_fields({"vehicle_model": " CAMRY "}).values, {"vehicle_model": "CAMRY"})

    def test_free_text_addresses_and_vehicle_identifiers_are_only_trimmed(self):
        fields = {
            "issue_description": "\tПовреждение\n  при осмотре ",
            "location_address": " Учебный проезд,   02 ",
            "destination_address": "  Макетный проезд, 03 ",
            "vehicle_license_plate": " ab  001 ",
            "vehicle_vin": " 00deMo-  X ",
            "execution_conditions": {"details": "  Ворота\n  2 м  "},
        }
        self.assertEqual(normalize_request_fields(fields).values, {
            "issue_description": "Повреждение\n  при осмотре",
            "location_address": "Учебный проезд,   02",
            "destination_address": "Макетный проезд, 03",
            "vehicle_license_plate": "ab  001",
            "vehicle_vin": "00deMo-  X",
            "execution_conditions": {"details": "Ворота\n  2 м"},
        })

    def test_missing_null_false_empty_and_explicit_clear_remain_distinct(self):
        for fields in (
            {}, {"city": None}, {"city": ""}, {"service_type": "", "issue_type": ""},
            {"raw_text": "", "execution_conditions": {}}, {"execution_conditions": None},
            {"execution_conditions": {"wheels_locked": False, "access_restricted": None, "details": ""}},
            {"equipment_requirements": []}, {"equipment_requirements": None},
            {"city": None, "field_sources": {"city": {"source": "structured", "cleared": True}}},
        ):
            with self.subTest(fields=fields):
                result = normalize_request_fields(fields)
                self.assertEqual(result.values, fields)
                self.assertEqual(result.unmapped_paths, ())
                self.assertEqual(result.unsupported_paths, ())
        self.assertEqual(normalize_request_fields({"city": "\t "}).values, {"city": ""})

    def test_equipment_is_normalized_only_if_explicitly_supplied(self):
        fields = {"execution_conditions": {"wheels_locked": True}}
        self.assertEqual(normalize_request_fields(fields).values, fields)
        fields["equipment_requirements"] = ["  Подкатные\tтележки  ", " Новый  Код ", " WHEEL_DOLLIES "]
        result = normalize_request_fields(fields)
        self.assertEqual(result.values["equipment_requirements"], ["wheel_dollies", " Новый  Код ", "wheel_dollies"])
        self.assertEqual(result.unmapped_paths, ("equipment_requirements.1",))

    def test_unsupported_values_are_preserved_with_paths(self):
        fields = {
            "service_type": 42,
            "city": ["Москва"],
            "vehicle_year": "2024",
            "equipment_requirements": ["  ", False, {"code": "wheel_dollies"}],
            "execution_conditions": {"wheels_locked": "false", "access_restricted": 0, "details": [], "extra": 1},
        }
        result = normalize_request_fields(fields)
        self.assertEqual(result.values, fields)
        self.assertEqual(result.unmapped_paths, ())
        self.assertEqual(result.unsupported_paths, (
            "city", "equipment_requirements.0", "equipment_requirements.1", "equipment_requirements.2",
            "execution_conditions", "execution_conditions.access_restricted", "execution_conditions.details",
            "execution_conditions.wheels_locked", "service_type", "vehicle_year",
        ))
        for invalid_year in (False, 2024.0, 2**31, -(2**31) - 1):
            with self.subTest(year=invalid_year):
                result = normalize_request_fields({"vehicle_year": invalid_year})
                self.assertEqual(result.unsupported_paths, ("vehicle_year",))
        for field, value in (("equipment_requirements", "wheel_dollies"), ("execution_conditions", False)):
            with self.subTest(field=field):
                self.assertEqual(normalize_request_fields({field: value}).unsupported_paths, (field,))

    def test_snapshots_are_independent_and_metadata_is_untouched(self):
        fields = {
            "raw_text": " \tДТП.  \r\n",
            "evidence": {"issue_type": "ДТП.  \r\n"},
            "field_sources": {"city": {"cleared": True}},
            "missing_fields": [], "conflicts": [], "revision": 4, "validated_revision": None,
            "city": None, "issue_type": "ДТП",
            "equipment_requirements": ["Подкатные тележки"],
            "execution_conditions": {"details": "  Ворота  "},
        }
        snapshot = deepcopy(fields)
        result = normalize_request_fields(fields)
        self.assertEqual(fields, snapshot)
        self.assertEqual(result.original_values, snapshot)
        for key in (
            "raw_text", "evidence", "field_sources", "missing_fields", "conflicts", "revision", "validated_revision",
        ):
            self.assertEqual(result.values[key], snapshot[key])
        result.values["equipment_requirements"].append("new")
        result.values["execution_conditions"]["details"] = "changed"
        result.values["evidence"]["issue_type"] = "changed"
        self.assertEqual(fields, snapshot)
        self.assertEqual(result.original_values, snapshot)

    def test_values_and_diagnostics_are_idempotent(self):
        result = normalize_request_fields({
            "service_type": " Эвакуатор ", "issue_type": "сложная  причина ", "city": " СПб ",
            "vehicle_brand": "тойота", "vehicle_model": " camry ", "vehicle_category": " легковой ",
            "vehicle_year": "unknown", "equipment_requirements": ["WHEEL DOLLIES", "Нестандартное"],
            "execution_conditions": {"wheels_locked": False, "details": "  Подъезд  "},
        })
        repeated = normalize_request_fields(result.values)
        self.assertEqual(repeated.values, result.values)
        self.assertEqual(repeated.original_values, result.values)
        self.assertEqual(repeated.unmapped_paths, result.unmapped_paths)
        self.assertEqual(repeated.unsupported_paths, result.unsupported_paths)

    def test_structured_create_and_update_keep_field_presence(self):
        payload = ServiceRequestCreate(
            source_channel="api", service_type="  Замена колеса ", city=" Москва ", vehicle_year=2024,
        )
        result = normalize_request_fields(payload.model_dump(exclude_unset=True))
        normalized = ServiceRequestCreate.model_validate(result.values)
        self.assertEqual(normalized.service_type, "wheel_change")
        self.assertEqual(normalized.model_fields_set, payload.model_fields_set)

        payload = ServiceRequestUpdate(
            city=None, equipment_requirements=[], execution_conditions={"wheels_locked": False, "details": ""},
        )
        self.assertEqual(normalize_request_fields(payload.model_dump(exclude_unset=True)).values, {
            "city": None, "equipment_requirements": [], "execution_conditions": {"wheels_locked": False, "details": ""},
        })

    def test_nlp_v1_evidence_and_original_fields_are_preserved(self):
        raw_text = " \tТОЙОТА   CAMRY. СЕЛ\tАККУМУЛЯТОР. Колёса свободны.  \n"
        extracted: NLPResult = validate_nlp_result({
            "schema_version": 1, "provider": "gigachat", "input_revision": 7, "ai_confidence_score": None,
            "fields": {
                "service_type": None, "vehicle_brand": "ТОЙОТА", "vehicle_model": "CAMRY",
                "issue_type": "СЕЛ\tАККУМУЛЯТОР", "execution_conditions": {"wheels_locked": False},
            },
            "evidence": {
                "vehicle_brand": "ТОЙОТА", "vehicle_model": "ТОЙОТА   CAMRY",
                "issue_type": "СЕЛ\tАККУМУЛЯТОР", "execution_conditions.wheels_locked": "Колёса свободны",
            },
        }, raw_text)
        before = extracted.model_dump(exclude_unset=True)
        result = normalize_nlp_fields(extracted)
        self.assertEqual(result.values, {
            "service_type": None, "vehicle_brand": "Toyota", "vehicle_model": "Camry",
            "issue_type": "battery", "execution_conditions": {"wheels_locked": False},
        })
        self.assertEqual(extracted.model_dump(exclude_unset=True), before)
        self.assertEqual(result.original_values, before["fields"])
        self.assertEqual(validate_nlp_result(before, raw_text), extracted)

    def test_normalization_never_connects_or_resolves_a_host(self):
        with (
            patch("socket.socket.connect", side_effect=AssertionError("Network connection")) as connect,
            patch("socket.socket.connect_ex", side_effect=AssertionError("Network connection")) as connect_ex,
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS lookup")) as resolve,
        ):
            result = normalize_request_fields({"city": "СПб", "service_type": "эвакуатор"})
            self.assertEqual(result.values, {"city": "Санкт-Петербург", "service_type": "towing"})
        connect.assert_not_called()
        connect_ex.assert_not_called()
        resolve.assert_not_called()


class MockNormalizationCompatibilityTest(IsolatedAsyncioTestCase):
    async def test_mock_adapter_preserves_explicit_false_and_empty_equipment_offline(self):
        with patch.dict("os.environ", {}, clear=True):
            settings = NLPSettings(_env_file=None)
        text = "После ДТП нужен эвакуатор. Колёса не заблокированы. Специальных требований нет."
        with patch("httpx.AsyncClient", side_effect=AssertionError("HTTP client")) as http_client:
            async with create_nlp_adapter(settings) as adapter:
                self.assertIsInstance(adapter, MockNLPAdapter)
                extracted = await adapter.extract(text, 2)
                result = normalize_nlp_fields(extracted)
        http_client.assert_not_called()
        self.assertEqual(result.values, {
            "service_type": "towing", "issue_type": "accident", "issue_description": "ДТП",
            "execution_conditions": {"wheels_locked": False}, "equipment_requirements": [],
        })
        self.assertEqual(extracted.evidence["equipment_requirements"], "Специальных требований нет")
        self.assertEqual(result.values, result.original_values)

    async def test_mock_fixtures_keep_v1_and_legacy_projection_compatible(self):
        fixture = Path(__file__).resolve().parents[2] / "mock_data" / "sample_requests.json"
        for number, sample in enumerate(json.loads(fixture.read_text(encoding="utf-8")), start=1):
            with self.subTest(sample=number):
                text = sample["raw_text"]
                extracted = await MockNLPAdapter().extract(text, 1)
                snapshot = extracted.model_dump(exclude_unset=True)
                normalized = normalize_nlp_fields(extracted)
                self.assertEqual(validate_nlp_result(snapshot, text), extracted)
                self.assertEqual(extracted.model_dump(exclude_unset=True), snapshot)
                self.assertEqual(normalized.values, normalize_request_fields(normalized.values).values)
                legacy, confidence = parse_request_text(text)
                for field in ("city", "vehicle_brand", "vehicle_model", "issue_type"):
                    self.assertEqual(getattr(legacy, field), getattr(extracted.fields, field))
                self.assertEqual(legacy.issue_details, extracted.fields.issue_description)
                self.assertEqual(confidence, extracted.ai_confidence_score)
