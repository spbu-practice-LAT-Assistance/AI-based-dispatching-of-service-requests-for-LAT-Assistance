from copy import deepcopy
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from schemas.nlp import NLPResult
from schemas.request import ServiceRequestCreate
from services.mock_nlp import MockNLPAdapter
from services.request_merge import merge_request_fields
from services.request_normalization import normalize_nlp_fields, normalize_request_fields
from services.request_validation import (
    ReadinessBlocker,
    ReadinessCode as Code,
    ReadinessRevisionMismatch,
    validate_request_readiness,
)


REVISION = 3
CONDITIONS = "execution_conditions"
WHEELS = f"{CONDITIONS}.wheels_locked"
ACCESS = f"{CONDITIONS}.access_restricted"
DETAILS = f"{CONDITIONS}.details"
EQUIPMENT = "equipment_requirements"


def complete_fields(**overrides):
    return {
        "revision": REVISION,
        "service_type": "towing",
        "city": "Москва",
        "location_address": "Учебный проезд, 7",
        "destination_address": "Сервисный бокс Маяк",
        "vehicle_category": "passenger_car",
        CONDITIONS: {"wheels_locked": False, "access_restricted": False},
        **overrides,
    }


def explicit_sources(fields, *, revision=REVISION, name="structured"):
    paths = set(fields) - {"revision", CONDITIONS}
    conditions = fields.get(CONDITIONS)
    if isinstance(conditions, dict):
        paths.update(f"{CONDITIONS}.{key}" for key in conditions)
    return {path: {"source": name, "revision": revision, "input_path": path} for path in sorted(paths)}


def merged_fields(fields, *, sources=None, facts=None, revision=REVISION):
    facts = facts or {}
    evidence = {path: "Синтетическая цитата" for path, value in facts.items() if value is not None}
    nlp = NLPResult(
        schema_version=1, provider="mock", input_revision=revision, fields=facts,
        evidence=evidence, ai_confidence_score=None,
    )
    return merge_request_fields(fields, explicit_sources(fields) if sources is None else sources, nlp, revision=revision)


def conflict(path, *, blocking=True, resolution=None):
    return {
        "field": path, "selected_value": "Синтетическое значение", "alternative_value": "Другое значение",
        "selected_source": "operator_confirmed", "alternative_source": "nlp",
        "blocking": blocking, "resolution": resolution,
    }


class ReadinessValidationTest(TestCase):
    def check_fields(self, fields, **kwargs):
        return validate_request_readiness(merged_fields(fields, **kwargs), revision=REVISION)

    def assert_reason(self, result, code, *paths):
        self.assertIn(ReadinessBlocker(code, paths), result.blocking_reasons)

    def test_complete_towing_without_optional_fields_is_ready(self):
        result = self.check_fields(complete_fields())
        self.assertTrue(result.ready)
        self.assertEqual(result.checked_revision, REVISION)
        self.assertEqual(result.missing_fields, [])
        self.assertEqual(result.blocking_reasons, ())

    def test_empty_snapshot_requests_service_without_assuming_a_profile(self):
        result = self.check_fields({})
        self.assertFalse(result.ready)
        self.assertEqual(result.missing_fields, ["service_type"])
        self.assert_reason(result, Code.MISSING_FIELD, "service_type")

    def test_issue_does_not_supply_service(self):
        fields = complete_fields(issue_type="accident")
        del fields["service_type"]
        result = self.check_fields(fields)
        self.assertEqual(result.missing_fields, ["service_type"])
        self.assert_reason(result, Code.MISSING_FIELD, "service_type")

    def test_unknown_service_preserves_original_value_and_reports_only_its_path(self):
        original = "Учебный подвоз топлива"
        merged = merged_fields(complete_fields(service_type=original))
        result = validate_request_readiness(merged, revision=REVISION)
        self.assertEqual(result.missing_fields, ["service_type"])
        self.assert_reason(result, Code.UNKNOWN_SERVICE, "service_type")
        self.assertIsNone(merged.values["service_type"])
        self.assertEqual(merged.field_sources["service_type"]["original_value"], original)
        self.assertNotIn(original, repr(result))

    def test_known_non_towing_service_has_no_supported_profile(self):
        result = self.check_fields({"service_type": "jump_start"})
        self.assertFalse(result.ready)
        self.assertEqual(result.missing_fields, [])
        self.assert_reason(result, Code.UNSUPPORTED_DISPATCH_PROFILE, "service_type")

    def test_city_and_vehicle_category_are_required(self):
        for path in ("city", "vehicle_category"):
            with self.subTest(path=path):
                result = self.check_fields(complete_fields(**{path: None}))
                self.assertEqual(result.missing_fields, [path])
                self.assert_reason(result, Code.MISSING_FIELD, path)

    def test_city_and_category_outside_mock_dictionaries_are_usable(self):
        for category in ("Учебная категория", "01"):
            with self.subTest(category=category):
                merged = merged_fields(complete_fields(city="Учебноград", vehicle_category=category))
                self.assertIn("city", merged.diagnostics.existing_unmapped_paths)
                self.assertIn("vehicle_category", merged.diagnostics.existing_unmapped_paths)
                self.assertTrue(validate_request_readiness(merged, revision=REVISION).ready)

    def test_each_location_group_is_required(self):
        for prefix, group in (("location", "pickup_location"), ("destination", "destination_location")):
            with self.subTest(group=group):
                result = self.check_fields(complete_fields(**{f"{prefix}_address": None}))
                self.assertEqual(result.missing_fields, [group])
                self.assert_reason(result, Code.MISSING_FIELD, f"{prefix}_address", f"{prefix}_lat", f"{prefix}_lon")

    def test_city_only_and_placeholders_are_not_an_address(self):
        for address in (
            "Москва", "г.Москва", "г. Москва.", "Санкт Петербург", "Санкт‑Петербург",
            "адрес уточняется", "адрес назначения неизвестен", "-", "55.44, 37.11", "г. 55.44, 37.11",
        ):
            with self.subTest(address=address):
                result = self.check_fields(complete_fields(location_address=address))
                self.assertEqual(result.missing_fields, ["pickup_location"])
                self.assert_reason(result, Code.INSUFFICIENT_ADDRESS, "location_address")
        result = self.check_fields(complete_fields(city="Новый Учебноград", destination_address="г. Новый Учебноград"))
        self.assertEqual(result.missing_fields, ["destination_location"])

    def test_whitespace_address_is_missing_but_landmark_without_house_number_is_usable(self):
        result = self.check_fields(complete_fields(location_address="\t \n"))
        self.assertEqual(result.missing_fields, ["pickup_location"])
        self.assert_reason(result, Code.MISSING_FIELD, "location_address", "location_lat", "location_lon")
        self.assertTrue(self.check_fields(complete_fields(location_address="Въезд у учебного маяка")).ready)

    def test_valid_pairs_without_verified_location_do_not_replace_addresses(self):
        for prefix, group in (("location", "pickup_location"), ("destination", "destination_location")):
            with self.subTest(prefix=prefix):
                fields = complete_fields(**{f"{prefix}_address": None, f"{prefix}_lat": 59.8, f"{prefix}_lon": 30.1})
                sources = explicit_sources(fields)
                for path in (f"{prefix}_lat", f"{prefix}_lon"):
                    sources[path]["source"] = "operator_confirmed"
                result = self.check_fields(fields, sources=sources)
                self.assertEqual(result.missing_fields, [group])
                self.assert_reason(result, Code.UNVERIFIED_COORDINATES, f"{prefix}_lat", f"{prefix}_lon")
                self.assertEqual(len(result.blocking_reasons), 1)

    def test_valid_optional_pairs_including_zero_and_inclusive_limits(self):
        for lat, lon in ((0, 0.0), (-90, 180), (90, -180)):
            with self.subTest(latitude=lat, longitude=lon):
                self.assertTrue(self.check_fields(complete_fields(location_lat=lat, location_lon=lon)).ready)
        result = self.check_fields(complete_fields(destination_address=None, destination_lat=0, destination_lon=0))
        self.assert_reason(result, Code.UNVERIFIED_COORDINATES, "destination_lat", "destination_lon")
        self.assertEqual(result.missing_fields, ["destination_location"])

    def test_incomplete_pair_blocks_even_when_address_is_usable(self):
        result = self.check_fields(complete_fields(location_lat=0))
        self.assertFalse(result.ready)
        self.assertEqual(result.missing_fields, [])
        self.assert_reason(result, Code.INCOMPLETE_COORDINATES, "location_lat", "location_lon")

    def test_out_of_range_nonfinite_and_nonnumeric_coordinates_are_rejected(self):
        for lat, lon, invalid in (
            (90.01, 180, ("location_lat",)), (0, -181, ("location_lon",)),
            (float("nan"), float("inf"), ("location_lat", "location_lon")),
            (-float("inf"), 0, ("location_lat",)), (True, "30", ("location_lat", "location_lon")),
        ):
            with self.subTest(latitude=lat, longitude=lon):
                result = self.check_fields(complete_fields(location_address=None, location_lat=lat, location_lon=lon))
                self.assertEqual(result.missing_fields, ["pickup_location"])
                self.assert_reason(result, Code.INVALID_COORDINATE, *invalid)

    def test_invalid_optional_coordinates_do_not_discard_a_usable_address(self):
        result = self.check_fields(complete_fields(destination_lon=float("nan")))
        self.assertFalse(result.ready)
        self.assertEqual(result.missing_fields, [])
        self.assert_reason(result, Code.INCOMPLETE_COORDINATES, "destination_lat", "destination_lon")
        self.assert_reason(result, Code.INVALID_COORDINATE, "destination_lon")

    def test_absent_empty_or_null_conditions_leave_both_paths_missing(self):
        for conditions in (None, {}, {"wheels_locked": None, "access_restricted": None}):
            with self.subTest(conditions=conditions):
                result = self.check_fields(complete_fields(execution_conditions=conditions))
                self.assertEqual(result.missing_fields, [ACCESS, WHEELS])
                self.assert_reason(result, Code.MISSING_FIELD, ACCESS)

    def test_false_is_usable_for_each_condition_independently(self):
        for known, missing in ((WHEELS, ACCESS), (ACCESS, WHEELS)):
            with self.subTest(known=known):
                result = self.check_fields(complete_fields(execution_conditions={known.split(".", 1)[1]: False}))
                self.assertEqual(result.missing_fields, [missing])
                self.assert_reason(result, Code.MISSING_FIELD, missing)

    def test_invalid_chosen_conditions_are_reported_without_echoing_unknown_keys(self):
        for bad in ("учебная строка", {"wheels_locked": False, "access_restricted": False, "неизвестный ключ": True}):
            with self.subTest(conditions=bad):
                result = self.check_fields(complete_fields(execution_conditions=bad))
                self.assertFalse(result.ready)
                self.assert_reason(result, Code.INVALID_VALUE, CONDITIONS)
                self.assertNotIn("неизвестный ключ", repr(result))

    def test_wheel_lock_distinguishes_no_equipment_from_explicit_empty_list(self):
        for equipment, reason in ((None, Code.MISSING_FIELD), ([], Code.EQUIPMENT_REQUIRED)):
            with self.subTest(equipment=equipment):
                fields = complete_fields(
                    execution_conditions={"wheels_locked": True, "access_restricted": False},
                    equipment_requirements=equipment,
                )
                result = self.check_fields(fields)
                self.assertEqual(result.missing_fields, [EQUIPMENT])
                self.assert_reason(result, reason, EQUIPMENT)

    def test_no_special_conditions_need_neither_equipment_value_nor_explicit_empty_list(self):
        for equipment in (None, []):
            with self.subTest(equipment=equipment):
                self.assertTrue(self.check_fields(complete_fields(equipment_requirements=equipment)).ready)

    def test_explicit_known_equipment_can_cover_wheel_lock_only(self):
        fields = complete_fields(
            execution_conditions={"wheels_locked": True, "access_restricted": False},
            equipment_requirements=["Подкатные тележки"],
        )
        self.assertTrue(self.check_fields(fields).ready)
        fields[CONDITIONS]["access_restricted"] = True
        result = self.check_fields(fields)
        self.assert_reason(result, Code.EQUIPMENT_COVERAGE_UNCONFIRMED, EQUIPMENT)
        self.assertEqual(result.missing_fields, [EQUIPMENT])

    def test_free_form_details_need_clarification_of_equipment_coverage(self):
        fields = complete_fields(
            execution_conditions={"wheels_locked": False, "access_restricted": False, "details": "Въезд высотой 2 м"},
            equipment_requirements=["wheel_dollies"],
        )
        result = self.check_fields(fields, sources=explicit_sources(fields, name="operator_confirmed"))
        self.assert_reason(result, Code.EQUIPMENT_COVERAGE_UNCONFIRMED, EQUIPMENT)

    def test_unknown_equipment_blocks_even_when_both_flags_are_false(self):
        for wheels_locked in (False, True):
            with self.subTest(wheels_locked=wheels_locked):
                result = self.check_fields(complete_fields(
                    execution_conditions={"wheels_locked": wheels_locked, "access_restricted": False},
                    equipment_requirements=["wheel_dollies", "Учебный неизвестный код"],
                ))
                self.assertFalse(result.ready)
                self.assert_reason(result, Code.UNKNOWN_EQUIPMENT, EQUIPMENT)
                self.assertEqual(result.missing_fields, [EQUIPMENT] if wheels_locked else [])

    def test_nlp_equipment_alone_does_not_confirm_coverage_for_special_conditions(self):
        fields = complete_fields(execution_conditions={"wheels_locked": True, "access_restricted": False})
        result = self.check_fields(fields, facts={EQUIPMENT: ["wheel_dollies"]})
        self.assert_reason(result, Code.EQUIPMENT_CONFIRMATION_REQUIRED, EQUIPMENT)

    def test_legacy_or_missing_required_source_is_not_accepted(self):
        fields = complete_fields()
        sources = explicit_sources(fields)
        del sources["city"]
        merged = merged_fields(fields, sources=sources)
        self.assertEqual(merged.field_sources["city"]["source"], "legacy_unknown")
        for actual_sources in (merged.field_sources, sources):
            with self.subTest(sources=actual_sources):
                result = validate_request_readiness(replace(merged, field_sources=actual_sources), revision=REVISION)
                self.assertEqual(result.missing_fields, ["city"])
                self.assert_reason(result, Code.UNTRUSTED_SOURCE, "city")

    def test_current_nlp_fact_requires_a_matching_evidence_path(self):
        fields = complete_fields(city=None)
        sources = explicit_sources(fields)
        del sources["city"]
        merged = merged_fields(fields, sources=sources, facts={"city": "Москва"})
        self.assertTrue(validate_request_readiness(merged, revision=REVISION).ready)
        sources = deepcopy(merged.field_sources)
        sources["city"]["evidence_path"] = "service_type"
        result = validate_request_readiness(replace(merged, field_sources=sources), revision=REVISION)
        self.assert_reason(result, Code.UNTRUSTED_SOURCE, "city")

    def test_stale_nlp_facts_cannot_satisfy_required_fields(self):
        merged = merged_fields(complete_fields())
        sources = {**merged.field_sources, "city": {"source": "nlp", "revision": 2, "evidence_path": "city"}}
        result = validate_request_readiness(replace(merged, field_sources=sources), revision=REVISION)
        self.assertEqual(result.missing_fields, ["city"])
        self.assert_reason(result, Code.STALE_NLP_FACT, "city")

    def test_old_explicit_sources_are_usable_but_future_source_is_not(self):
        fields = complete_fields()
        for name in ("structured", "operator_confirmed"):
            with self.subTest(source=name):
                self.assertTrue(self.check_fields(fields, sources=explicit_sources(fields, revision=1, name=name)).ready)
        sources = explicit_sources(fields)
        sources["city"]["revision"] = REVISION + 1
        self.assert_reason(self.check_fields(fields, sources=sources), Code.UNTRUSTED_SOURCE, "city")

    def test_confirmed_parent_covers_present_leaves_without_own_metadata(self):
        fields = complete_fields()
        sources = explicit_sources(fields, revision=2)
        del sources[WHEELS], sources[ACCESS]
        sources[CONDITIONS] = {"source": "operator_confirmed", "revision": 1}
        self.assertTrue(self.check_fields(fields, sources=sources).ready)
        fields[CONDITIONS] = {"wheels_locked": False}
        self.assertEqual(self.check_fields(fields, sources=sources).missing_fields, [ACCESS])

    def test_leaf_and_parent_clears_do_not_satisfy_a_requirement(self):
        fields = complete_fields()
        sources = explicit_sources(fields)
        sources[WHEELS]["cleared"] = True
        result = self.check_fields(fields, sources=sources)
        self.assertEqual(result.missing_fields, [WHEELS])
        self.assert_reason(result, Code.FIELD_CLEARED, WHEELS)
        sources[CONDITIONS] = {"source": "operator_confirmed", "revision": 2, "cleared": True}
        result = self.check_fields(fields, sources=sources)
        self.assertEqual(result.missing_fields, [ACCESS, WHEELS])
        self.assert_reason(result, Code.FIELD_CLEARED, ACCESS)

    def test_complete_request_with_blocking_conflict_is_not_ready_even_with_resolution_string(self):
        merged = merged_fields(complete_fields())
        for resolution in (None, "operator_confirmed", "resolved"):
            with self.subTest(resolution=resolution):
                result = validate_request_readiness(
                    replace(merged, conflicts=[conflict("city", resolution=resolution)]), revision=REVISION,
                )
                self.assertFalse(result.ready)
                self.assertEqual(result.missing_fields, [])
                self.assert_reason(result, Code.BLOCKING_CONFLICT, "city")

    def test_nonblocking_conflict_does_not_prevent_readiness(self):
        merged = merged_fields(complete_fields(issue_type="ДТП"), facts={"issue_type": "battery"})
        self.assertEqual(len(merged.conflicts), 1)
        self.assertFalse(merged.conflicts[0]["blocking"])
        self.assertTrue(validate_request_readiness(merged, revision=REVISION).ready)

    def test_blocking_conflict_with_unrecognized_path_does_not_echo_input(self):
        merged = merged_fields(complete_fields())
        result = validate_request_readiness(
            replace(merged, conflicts=[conflict("Учебное произвольное значение")]), revision=REVISION,
        )
        self.assertEqual(result.blocking_reasons, (ReadinessBlocker(Code.BLOCKING_CONFLICT, ()),))

    def test_rejected_vehicle_fact_blocks_even_with_no_missing_fields_or_conflict(self):
        merged = merged_fields(complete_fields(vehicle_brand="Toyota"), facts={"vehicle_model": "X5"})
        self.assertEqual(merged.conflicts, [])
        self.assertEqual(merged.diagnostics.rejected_nlp_paths, ("vehicle_model",))
        result = validate_request_readiness(merged, revision=REVISION)
        self.assertFalse(result.ready)
        self.assertEqual(result.missing_fields, [])
        self.assert_reason(result, Code.REJECTED_NLP_FACT, "vehicle_model")

    def test_rejected_condition_is_significant_but_rejected_optional_description_is_not(self):
        merged = merged_fields(complete_fields())
        diagnostics = replace(merged.diagnostics, rejected_nlp_paths=(ACCESS, "issue_description"))
        result = validate_request_readiness(replace(merged, diagnostics=diagnostics), revision=REVISION)
        self.assertEqual(result.blocking_reasons, (ReadinessBlocker(Code.REJECTED_NLP_FACT, (ACCESS,)),))

    def test_selected_unsupported_value_differs_from_an_unsupported_nlp_alternative(self):
        merged = merged_fields(complete_fields(vehicle_category=["invalid"], vehicle_year="wrong"))
        result = validate_request_readiness(merged, revision=REVISION)
        self.assertEqual(result.missing_fields, ["vehicle_category"])
        self.assertEqual(result.blocking_reasons, (ReadinessBlocker(Code.INVALID_VALUE, ("vehicle_category",)),))

        merged = merged_fields(complete_fields())
        diagnostics = replace(merged.diagnostics, nlp_unsupported_paths=("city",))
        self.assertTrue(validate_request_readiness(replace(merged, diagnostics=diagnostics), revision=REVISION).ready)
        sources = {**merged.field_sources, "city": {"source": "nlp", "revision": REVISION, "evidence_path": "city"}}
        result = validate_request_readiness(
            replace(merged, diagnostics=diagnostics, field_sources=sources), revision=REVISION,
        )
        self.assert_reason(result, Code.INVALID_VALUE, "city")

    def test_missing_codes_are_unique_and_outputs_are_deterministic_without_mutation(self):
        merged = merged_fields(complete_fields(location_address="-", location_lat=91, execution_conditions={}))
        merged = replace(merged, conflicts=[conflict("city"), conflict("city")])
        snapshot = deepcopy(merged)
        first = validate_request_readiness(merged, revision=REVISION)
        second = validate_request_readiness(merged, revision=REVISION)
        self.assertEqual(first, second)
        self.assertEqual(first.missing_fields, [ACCESS, WHEELS, "pickup_location"])
        self.assertEqual(first.blocking_reasons.count(ReadinessBlocker(Code.BLOCKING_CONFLICT, ("city",))), 1)
        self.assertEqual(merged, snapshot)

    def test_revision_mismatch_in_snapshot_or_merge_envelope_is_rejected(self):
        for merged, revision in (
            (merged_fields(complete_fields(revision=2)), REVISION),
            (merged_fields({}), REVISION + 1),
            (merged_fields(complete_fields(revision=None)), REVISION),
            (merged_fields({}), True),
        ):
            with self.subTest(revision=revision, snapshot_revision=merged.values.get("revision")):
                with self.assertRaisesRegex(ReadinessRevisionMismatch, "^readiness_revision_mismatch$"):
                    validate_request_readiness(merged, revision=revision)

    def test_validation_uses_no_network(self):
        merged = merged_fields(complete_fields())
        with (
            patch("socket.socket.connect", side_effect=AssertionError("Network access")) as connect,
            patch("socket.socket.connect_ex", side_effect=AssertionError("Network access")) as connect_ex,
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS access")) as resolve,
        ):
            self.assertTrue(validate_request_readiness(merged, revision=REVISION).ready)
        connect.assert_not_called()
        connect_ex.assert_not_called()
        resolve.assert_not_called()


class MockReadinessPipelineTest(IsolatedAsyncioTestCase):
    async def pipeline(self, raw_text, **structured_fields):
        request = ServiceRequestCreate(source_channel="api", raw_text=raw_text, **structured_fields)
        fields = request.model_dump(exclude_unset=True)
        normalized = normalize_request_fields(fields)
        nlp = await MockNLPAdapter().extract(raw_text, REVISION)
        merge = merge_request_fields(normalized.values, explicit_sources(fields), nlp, revision=REVISION)
        return nlp, merge, validate_request_readiness(merge, revision=REVISION)

    async def test_complete_structured_request_with_additional_text(self):
        fields = complete_fields(service_type="Эвакуация ТС", city="Учебноград")
        del fields["revision"]
        text = "После ДТП нужен эвакуатор. Колёса свободны. Подъезд свободен."
        nlp, merged, result = await self.pipeline(text, **fields)
        self.assertTrue(result.ready)
        self.assertEqual(merged.values["raw_text"], text)
        self.assertEqual(normalize_nlp_fields(nlp).values["issue_type"], "accident")
        self.assertEqual(nlp.evidence["issue_type"], "ДТП")

    async def test_incomplete_accident_request_keeps_nlp_facts_and_reports_missing_information(self):
        _, merged, result = await self.pipeline("После ДТП нужен эвакуатор. Колёса заблокированы.")
        self.assertFalse(result.ready)
        self.assertEqual(merged.values["service_type"], "towing")
        self.assertTrue(merged.values[CONDITIONS]["wheels_locked"])
        self.assertNotIn(EQUIPMENT, merged.values)
        self.assertEqual(result.missing_fields, [
            "city", "destination_location", EQUIPMENT, ACCESS, "pickup_location", "vehicle_category",
        ])

    async def test_complete_request_with_city_conflict_cannot_dispatch(self):
        fields = complete_fields()
        del fields["revision"]
        _, merged, result = await self.pipeline("Казань. После ДТП нужен эвакуатор.", **fields)
        self.assertEqual(len(merged.conflicts), 1)
        self.assertEqual(result.missing_fields, [])
        self.assertFalse(result.ready)
        self.assertIn(ReadinessBlocker(Code.BLOCKING_CONFLICT, ("city",)), result.blocking_reasons)
