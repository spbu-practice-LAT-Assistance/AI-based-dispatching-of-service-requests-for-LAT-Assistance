from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from nlp_config import NLPSettings
from schemas.nlp import EVIDENCE_PATHS, NLPResult
from schemas.request import ServiceRequestUpdate
from services.nlp import validate_nlp_result
from services.request_merge import InvalidMergeNLPResult, NLPRevisionMismatch, merge_request_fields


REVISION = 3


def extracted(fields=None, *, evidence=None, revision=REVISION):
    fields = fields or {}
    leaves = {path: value for path, value in fields.items() if path != "execution_conditions"}
    leaves.update({f"execution_conditions.{name}": value for name, value in (fields.get("execution_conditions") or {}).items()})
    if evidence is None:
        evidence = {path: f"Учебная цитата {number}" for number, path in enumerate(sorted(leaves)) if leaves[path] is not None}
    return validate_nlp_result({
        "schema_version": 1, "input_revision": revision, "provider": "mock",
        "fields": fields, "evidence": evidence, "ai_confidence_score": None,
    }, "\n".join(evidence.values()))


def source(path, name="structured", *, cleared=False):
    entry = {"source": name, "revision": 2}
    if name == "structured":
        entry["input_path"] = path
    if cleared:
        entry["cleared"] = True
    return entry


class RequestMergeTest(TestCase):
    def merge(self, fields=None, sources=None, facts=None):
        return merge_request_fields(fields or {}, sources, extracted(facts), revision=REVISION)

    def test_nlp_fills_absent_fields_and_links_evidence(self):
        result = self.merge({"raw_text": "  Учебное обращение\r\n"}, facts={"city": "СПб"})
        self.assertEqual(result.values, {"raw_text": "  Учебное обращение\r\n", "city": "Санкт-Петербург"})
        self.assertEqual(result.field_sources, {
            "city": {"source": "nlp", "revision": REVISION, "evidence_path": "city"},
        })
        self.assertEqual(result.conflicts, [])

    def test_structured_and_operator_confirmed_win_and_keep_provenance(self):
        for name in ("structured", "operator_confirmed"):
            with self.subTest(source=name):
                provenance = {"city": source("city", name)}
                result = self.merge({"city": "Санкт-Петербург"}, provenance, {"city": "Москва"})
                self.assertEqual(result.values["city"], "Санкт-Петербург")
                self.assertEqual(result.field_sources, provenance)
                self.assertEqual(result.conflicts, [{
                    "field": "city", "selected_value": "Санкт-Петербург", "alternative_value": "Москва",
                    "selected_source": name, "alternative_source": "nlp", "blocking": True, "resolution": None,
                }])

    def test_canonical_equivalence_does_not_conflict_or_promote_source(self):
        fields = {"service_type": "Эвакуация ТС", "issue_type": "ДТП", "city": "СПб"}
        sources = {key: source(key, "operator_confirmed" if key == "city" else "structured") for key in fields}
        result = self.merge(fields, sources, {"service_type": "towing", "issue_type": "accident", "city": "Санкт-Петербург"})
        self.assertEqual(result.values, {"service_type": "towing", "issue_type": "accident", "city": "Санкт-Петербург"})
        self.assertEqual(result.field_sources, sources)
        self.assertEqual(result.conflicts, [])

    def test_issue_conflict_is_nonblocking_and_addresses_are_compared_literally(self):
        fields = {"issue_type": "ДТП", "location_address": "Учебная ул., 2"}
        result = self.merge(fields, {key: source(key) for key in fields}, {
            "issue_type": "fuel", "location_address": "Учебная улица, 2",
        })
        self.assertEqual([(conflict["field"], conflict["blocking"]) for conflict in result.conflicts], [
            ("issue_type", False), ("location_address", True),
        ])

    def test_protected_false_and_empty_array_win(self):
        fields = {"execution_conditions": {"wheels_locked": False}, "equipment_requirements": []}
        sources = {path: source(path) for path in ("execution_conditions.wheels_locked", "equipment_requirements")}
        result = self.merge(fields, sources, {
            "execution_conditions": {"wheels_locked": True}, "equipment_requirements": ["wheel_dollies"],
        })
        self.assertEqual(result.values, fields)
        self.assertEqual(result.field_sources, sources)
        self.assertEqual([item["selected_value"] for item in result.conflicts], [[], False])

    def test_nlp_false_and_empty_array_are_facts(self):
        fields = {"execution_conditions": {"access_restricted": False}, "equipment_requirements": []}
        result = self.merge({"execution_conditions": None, "equipment_requirements": None}, facts=fields)
        self.assertEqual(result.values, fields)
        self.assertEqual(set(result.field_sources), {"execution_conditions.access_restricted", "equipment_requirements"})
        self.assertTrue(all(entry["source"] == "nlp" for entry in result.field_sources.values()))

    def test_nlp_null_is_absence_for_top_level_and_leaf(self):
        fields = {"city": "Москва", "execution_conditions": {"details": "Учебные ворота"}}
        sources = {path: source(path) for path in ("city", "execution_conditions.details")}
        for conditions in ({"details": None, "access_restricted": None}, None):
            with self.subTest(conditions=conditions):
                result = self.merge(fields, sources, {"city": None, "execution_conditions": conditions, "issue_type": None})
                self.assertEqual(result.values, fields)
                self.assertEqual(result.field_sources, sources)
                self.assertEqual(result.conflicts, [])

    def test_structured_and_confirmed_clears_block_nlp_even_if_value_is_absent(self):
        for name in ("structured", "operator_confirmed"):
            with self.subTest(source=name):
                sources = {"city": source("city", name, cleared=True)}
                result = self.merge(sources=sources, facts={"city": "Москва"})
                self.assertEqual(result.values, {"city": None})
                self.assertEqual(result.field_sources, sources)
                self.assertIsNone(result.conflicts[0]["selected_value"])
                self.assertEqual(result.conflicts[0]["selected_source"], name)

    def test_cleared_condition_leaf_leaves_other_leaves_open(self):
        path = "execution_conditions.wheels_locked"
        result = self.merge(
            {"execution_conditions": {"wheels_locked": None}}, {path: source(path, cleared=True)},
            {"execution_conditions": {"wheels_locked": True, "access_restricted": False}},
        )
        self.assertEqual(result.values, {"execution_conditions": {"wheels_locked": None, "access_restricted": False}})
        self.assertEqual(result.conflicts[0]["field"], path)
        self.assertEqual(result.field_sources["execution_conditions.access_restricted"]["source"], "nlp")

    def test_whole_condition_clear_protects_every_leaf(self):
        for name in ("structured", "operator_confirmed"):
            with self.subTest(source=name):
                sources = {"execution_conditions": source("execution_conditions", name, cleared=True)}
                result = self.merge({"execution_conditions": None}, sources, {
                    "execution_conditions": {"wheels_locked": True, "details": "Учебные ворота"},
                })
                self.assertEqual(result.values, {"execution_conditions": None})
                self.assertEqual(result.field_sources, sources)
                self.assertEqual([item["field"] for item in result.conflicts], [
                    "execution_conditions.details", "execution_conditions.wheels_locked",
                ])
                self.assertTrue(all(item["selected_source"] == name for item in result.conflicts))

    def test_parent_confirmation_protects_present_and_absent_conditions(self):
        fields = {"execution_conditions": {"wheels_locked": False}, "equipment_requirements": []}
        sources = {
            "execution_conditions": source("execution_conditions", "operator_confirmed"),
            "equipment_requirements": source("equipment_requirements"),
        }
        facts = extracted({
            "execution_conditions": {"wheels_locked": True, "access_restricted": True},
            "equipment_requirements": ["wheel_dollies"],
        })
        original = deepcopy((fields, sources, facts.model_dump()))
        result = merge_request_fields(fields, sources, facts, revision=REVISION)
        conflicts = {item["field"]: item for item in result.conflicts}
        self.assertEqual(conflicts["execution_conditions.wheels_locked"]["selected_source"], "operator_confirmed")
        self.assertIs(conflicts["execution_conditions.wheels_locked"]["selected_value"], False)
        self.assertEqual(conflicts["execution_conditions.access_restricted"]["selected_source"], "operator_confirmed")
        self.assertIsNone(conflicts["execution_conditions.access_restricted"]["selected_value"])
        self.assertEqual(result.values, fields)
        self.assertEqual(result.field_sources, sources)
        self.assertEqual(result.diagnostics.legacy_unknown_paths, ())
        self.assertEqual(merge_request_fields(result.values, result.field_sources, facts, revision=REVISION), result)
        self.assertEqual((fields, sources, facts.model_dump()), original)

    def test_parent_confirmation_does_not_rewrite_explicit_leaf_sources(self):
        parent = "execution_conditions"
        wheels, access, details = (f"{parent}.{name}" for name in ("wheels_locked", "access_restricted", "details"))
        sources = {
            parent: source(parent, "operator_confirmed"),
            wheels: source(wheels),
            access: source(access, "operator_confirmed", cleared=True),
            details: source(details, "nlp"),
        }
        result = self.merge(
            {parent: {"wheels_locked": False, "details": "Прежняя цитата"}}, sources,
            {parent: {"wheels_locked": True, "access_restricted": True, "details": "Новая цитата"}},
        )
        self.assertEqual(result.values, {parent: {"wheels_locked": False, "access_restricted": None}})
        self.assertEqual(result.field_sources, {path: entry for path, entry in sources.items() if path != details})
        self.assertEqual(result.diagnostics.removed_nlp_paths, (details,))
        self.assertEqual({item["field"] for item in result.conflicts}, {wheels, access, details})
        self.assertTrue(all(item["selected_source"] == "operator_confirmed" for item in result.conflicts))

    def test_confirmed_parent_clear_wins_over_conflicting_leaf_metadata(self):
        parent = "execution_conditions"
        wheels = f"{parent}.wheels_locked"
        sources = {parent: source(parent, "operator_confirmed", cleared=True), wheels: source(wheels)}
        result = self.merge({parent: {"wheels_locked": False}}, sources, {parent: {"wheels_locked": True}})
        self.assertEqual(result.values, {parent: None})
        self.assertEqual(result.field_sources, sources)
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0]["selected_source"], "operator_confirmed")
        self.assertIsNone(result.conflicts[0]["selected_value"])

    def test_mixed_condition_provenance_is_respected(self):
        sources = {
            "execution_conditions.wheels_locked": source("execution_conditions.wheels_locked", "nlp"),
            "execution_conditions.access_restricted": source("execution_conditions.access_restricted"),
            "execution_conditions.details": source("execution_conditions.details", "operator_confirmed"),
        }
        result = self.merge({"execution_conditions": {
            "wheels_locked": True, "access_restricted": False, "details": "Учебные ворота",
        }}, sources, {"execution_conditions": {"details": "Другие ворота"}})
        self.assertEqual(result.values, {"execution_conditions": {"access_restricted": False, "details": "Учебные ворота"}})
        self.assertEqual(result.diagnostics.removed_nlp_paths, ("execution_conditions.wheels_locked",))
        self.assertEqual(result.conflicts[0]["selected_source"], "operator_confirmed")

    def test_empty_nlp_result_removes_every_applicable_old_nlp_path(self):
        fields = {
            "service_type": "towing", "issue_type": "accident", "issue_description": "Учебное ДТП",
            "city": "Москва", "location_address": "Учебный адрес подачи", "destination_address": "Учебный адрес доставки",
            "vehicle_category": "легковой", "vehicle_brand": "Toyota", "vehicle_model": "Camry", "vehicle_year": 2024,
            "vehicle_license_plate": "demo-007", "vehicle_vin": "demo-vin", "equipment_requirements": [],
            "execution_conditions": {"wheels_locked": True, "access_restricted": False, "details": "Учебные ворота"},
            "raw_text": "  Учебный текст \n", "location_lat": 0.0,
        }
        sources = {path: source(path, "nlp") for path in sorted(EVIDENCE_PATHS)}
        sources["raw_text"] = source("raw_text")
        # Old Mock provenance used parsed_field without an evidence reference.
        sources["issue_description"]["parsed_field"] = "issue_details"
        result = self.merge(fields, sources)
        self.assertEqual(result.values, {"raw_text": fields["raw_text"], "location_lat": 0.0})
        self.assertEqual(result.field_sources, {"raw_text": sources["raw_text"]})
        self.assertEqual(result.diagnostics.removed_nlp_paths, tuple(sorted(EVIDENCE_PATHS)))
        self.assertEqual(result.conflicts, [])

    def test_explicit_empty_conditions_are_restored_after_nlp_leaf_expires(self):
        parent = {"execution_conditions": source("execution_conditions")}
        introduced = self.merge({"execution_conditions": {}}, parent, {"execution_conditions": {"wheels_locked": False}})
        repeated = self.merge(introduced.values, introduced.field_sources)
        self.assertEqual(repeated.values, {"execution_conditions": {}})
        self.assertEqual(repeated.field_sources, parent)

    def test_old_nlp_facts_are_replaced_by_fresh_evidence(self):
        result = self.merge({"city": "Москва", "equipment_requirements": []}, {
            "city": source("city", "nlp"), "equipment_requirements": source("equipment_requirements", "nlp"),
        }, {"city": "Казань", "equipment_requirements": None})
        self.assertEqual(result.values, {"city": "Казань"})
        self.assertEqual(result.field_sources["city"]["revision"], REVISION)
        self.assertEqual(result.conflicts, [])

    def test_legacy_without_source_stays_legacy_for_equal_or_different_nlp_fact(self):
        fields = {"city": "СПб", "equipment_requirements": [], "execution_conditions": {"wheels_locked": False}}
        for nlp_city, expected_conflicts in (("Санкт-Петербург", 0), ("Москва", 1)):
            with self.subTest(city=nlp_city):
                result = self.merge(fields, facts={"city": nlp_city})
                self.assertEqual(result.values, fields)
                self.assertEqual(result.field_sources["city"], {"source": "legacy_unknown"})
                self.assertEqual(result.diagnostics.legacy_unknown_paths, (
                    "city", "equipment_requirements", "execution_conditions.wheels_locked",
                ))
                self.assertEqual(len(result.conflicts), expected_conflicts)
                if result.conflicts:
                    self.assertEqual(result.conflicts[0]["selected_source"], "legacy_unknown")
                    self.assertTrue(result.conflicts[0]["blocking"])

    def test_current_conflicts_are_recomputed_without_history_or_duplicates(self):
        fields, sources = {"city": "Москва"}, {"city": source("city")}
        first = self.merge(fields, sources, {"city": "Казань"})
        repeated = self.merge(first.values, first.field_sources, {"city": "Казань"})
        self.assertEqual(first, repeated)
        self.assertEqual(len(first.conflicts), 1)
        for facts in ({}, {"city": "Москва"}):
            with self.subTest(facts=facts):
                current = self.merge(first.values, first.field_sources, facts)
                self.assertEqual(current.conflicts, [])

    def test_provenance_references_exact_original_evidence_without_copying_it(self):
        evidence = {"issue_type": "СЕЛ\tАККУМУЛЯТОР", "execution_conditions.wheels_locked": "Колёса  свободны"}
        nlp = extracted({"issue_type": "СЕЛ\tАККУМУЛЯТОР", "execution_conditions": {"wheels_locked": False}}, evidence=evidence)
        result = merge_request_fields({}, {}, nlp, revision=REVISION)
        self.assertEqual(result.values["issue_type"], "battery")
        for path, entry in result.field_sources.items():
            self.assertEqual(nlp.evidence[entry["evidence_path"]], evidence[path])
            self.assertNotIn("evidence", entry)
        self.assertEqual(nlp.fields.issue_type, "СЕЛ\tАККУМУЛЯТОР")
        self.assertEqual(nlp.evidence, evidence)

    def test_inputs_are_immutable_and_merge_is_deterministic(self):
        fields = {"raw_text": "  Учебный текст\t", "equipment_requirements": ["Новый код"], "revision": 3, "validated_revision": None}
        sources = {"equipment_requirements": source("equipment_requirements")}
        nlp = extracted({"equipment_requirements": [], "execution_conditions": {"wheels_locked": False}})
        original = deepcopy((fields, sources, nlp.model_dump(exclude_unset=True)))
        result = merge_request_fields(fields, sources, nlp, revision=REVISION)
        self.assertEqual(result, merge_request_fields(fields, sources, nlp, revision=REVISION))
        self.assertEqual(result.values["revision"], 3)
        self.assertIsNone(result.values["validated_revision"])
        result.values["equipment_requirements"].append("Другое")
        self.assertEqual(result.conflicts[0]["selected_value"], ["Новый код"])
        result.field_sources["equipment_requirements"]["source"] = "nlp"
        result.conflicts[0]["alternative_value"].append("Другое")
        self.assertEqual((fields, sources, nlp.model_dump(exclude_unset=True)), original)
        self.assertNotIn("Новый код", repr(result))

    def test_revision_mismatch_and_invalid_result_have_safe_errors(self):
        nlp = extracted({"city": "Город из цитаты"}, revision=REVISION + 1)
        with self.assertRaisesRegex(NLPRevisionMismatch, "^nlp_revision_mismatch$"):
            merge_request_fields({}, {}, nlp, revision=REVISION)
        damaged = NLPResult.model_construct(**{**nlp.__dict__, "evidence": {}})
        with self.assertRaisesRegex(InvalidMergeNLPResult, "^invalid_merge_nlp_result$"):
            merge_request_fields({}, {}, damaged, revision=REVISION + 1)

    def test_model_is_normalized_using_accepted_brand_from_other_source(self):
        result = self.merge({"vehicle_brand": "тойота"}, {"vehicle_brand": source("vehicle_brand")}, {"vehicle_model": " cAMRY "})
        self.assertEqual(result.values, {"vehicle_brand": "Toyota", "vehicle_model": "Camry"})
        self.assertEqual(result.diagnostics.nlp_unmapped_paths, ())
        self.assertEqual(result.field_sources["vehicle_model"]["source"], "nlp")

    def test_rejected_or_incompatible_brand_does_not_create_a_vehicle_combination(self):
        for facts in ({"vehicle_brand": "BMW", "vehicle_model": "x5"}, {"vehicle_model": "x5"}):
            with self.subTest(facts=facts):
                result = self.merge({"vehicle_brand": "Toyota"}, {"vehicle_brand": source("vehicle_brand")}, facts)
                self.assertEqual(result.values, {"vehicle_brand": "Toyota"})
                self.assertEqual(result.diagnostics.rejected_nlp_paths, ("vehicle_model",))
                self.assertEqual([item["field"] for item in result.conflicts], ["vehicle_brand"] if "vehicle_brand" in facts else [])
        result = self.merge({"vehicle_model": "Camry"}, {"vehicle_model": source("vehicle_model")},
                            {"vehicle_brand": "BMW", "vehicle_model": "X5"})
        self.assertEqual(result.values, {"vehicle_model": "Camry"})
        self.assertEqual(result.diagnostics.rejected_nlp_paths, ("vehicle_brand", "vehicle_model"))
        fields = {"vehicle_brand": "Toyota", "vehicle_model": "Camry"}
        sources = {path: source(path) for path in fields}
        result = self.merge(fields, sources, {"vehicle_brand": "BMW", "vehicle_model": "x5"})
        self.assertEqual(result.values, fields)
        self.assertEqual([item["field"] for item in result.conflicts], ["vehicle_brand", "vehicle_model"])
        self.assertEqual(result.conflicts[1]["alternative_value"], "x5")

    def test_unmapped_and_unsupported_values_remain_available(self):
        fields = {"service_type": "  Подвоз топлива ", "city": "Учебноград", "vehicle_year": "2024"}
        sources = {path: source(path) for path in fields}
        result = self.merge(fields, sources, {"service_type": "towing", "vehicle_category": "учебная категория"})
        self.assertEqual(result.values, {**fields, "service_type": None, "vehicle_category": "учебная категория"})
        self.assertEqual(result.field_sources["service_type"], {**sources["service_type"], "original_value": fields["service_type"]})
        self.assertEqual(result.diagnostics.existing_unmapped_paths, ("city", "service_type"))
        self.assertEqual(result.diagnostics.existing_unsupported_paths, ("vehicle_year",))
        self.assertEqual(result.diagnostics.nlp_unmapped_paths, ("vehicle_category",))
        self.assertEqual(result.conflicts[0]["selected_value"], None)
        repeated = self.merge(result.values, result.field_sources)
        self.assertIsNone(repeated.values["service_type"])
        self.assertEqual(repeated.field_sources["service_type"], result.field_sources["service_type"])
        updated = self.merge({"service_type": "towing"}, repeated.field_sources)
        self.assertEqual(updated.field_sources["service_type"], sources["service_type"])
        cleared_source = {**result.field_sources["service_type"], "cleared": True}
        cleared = self.merge(
            result.values, {**result.field_sources, "service_type": cleared_source}, {"service_type": "towing"},
        )
        self.assertIsNone(cleared.values["service_type"])
        self.assertNotIn("original_value", cleared.field_sources["service_type"])
        self.assertEqual(cleared.diagnostics.existing_unmapped_paths, ("city",))

    def test_distinct_unknown_strings_are_not_equivalent(self):
        result = self.merge({"city": "Учебноград"}, {"city": source("city")}, {"city": "Макетоград"})
        self.assertEqual(result.values["city"], "Учебноград")
        self.assertEqual(result.conflicts[0]["alternative_value"], "Макетоград")
        self.assertEqual(result.diagnostics.existing_unmapped_paths, ("city",))
        self.assertEqual(result.diagnostics.nlp_unmapped_paths, ("city",))

    def test_nlp_model_can_be_rejected_without_a_field_conflict(self):
        result = self.merge({"vehicle_brand": "Toyota"}, {"vehicle_brand": source("vehicle_brand")}, {
            "vehicle_model": "X5",
        })
        self.assertEqual(result.conflicts, [])
        self.assertEqual(result.diagnostics.rejected_nlp_paths, ("vehicle_model",))
        self.assertNotIn("vehicle_model", result.values)
        self.assertNotIn("vehicle_model", result.field_sources)

    def test_equipment_diagnostics_keep_array_level_provenance(self):
        result = self.merge(facts={"equipment_requirements": ["Подкатные тележки", "Новый код"]})
        self.assertEqual(result.values, {"equipment_requirements": ["wheel_dollies", "Новый код"]})
        self.assertEqual(set(result.field_sources), {"equipment_requirements"})
        self.assertEqual(result.diagnostics.nlp_unmapped_paths, ("equipment_requirements.1",))

    def test_merge_never_connects_or_resolves_hosts(self):
        facts = extracted({"city": "Казань"})
        with (
            patch("socket.socket.connect", side_effect=AssertionError("Network access")) as connect,
            patch("socket.socket.connect_ex", side_effect=AssertionError("Network access")) as connect_ex,
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS access")) as resolve,
        ):
            self.assertEqual(merge_request_fields({}, None, facts, revision=REVISION).values, {"city": "Казань"})
        connect.assert_not_called()
        connect_ex.assert_not_called()
        resolve.assert_not_called()


class IntakeMergeRegressionTest(TestCase):
    @classmethod
    def setUpClass(cls):
        # Only the intake module uses ORM metadata. No connection is opened here.
        with (
            patch.dict(NLPSettings.model_config, {"env_file": None}),
            patch.dict("os.environ", {"DATABASE_URL": "postgresql+asyncpg://synthetic@localhost/synthetic"}, clear=True),
        ):
            from services.request_intake import prepare_input_changes, structured_sources

        cls.prepare_input_changes = staticmethod(prepare_input_changes)
        cls.structured_sources = staticmethod(structured_sources)

    def new_request(self, **fields):
        sources = self.structured_sources({}, fields, 1)
        return SimpleNamespace(
            **{"raw_text": "Учебная заявка", "service_type": None, "execution_conditions": None, **fields},
            field_sources=sources, revision=1,
        )

    def apply_patch(self, request, **proposed):
        snapshot = deepcopy(vars(request))
        body = ServiceRequestUpdate(**proposed).model_dump(exclude_unset=True)
        changes, sources = self.prepare_input_changes(request, body)
        self.assertEqual(vars(request), snapshot)
        if changes or sources != request.field_sources:
            vars(request).update(changes)
            request.field_sources = sources
            request.revision += 1

    def merge_request(self, request, **facts):
        fields = {name: getattr(request, name) for name in ("raw_text", "service_type", "execution_conditions")}
        return merge_request_fields(
            fields, request.field_sources, extracted(facts, revision=request.revision), revision=request.revision,
        )

    def persist_unknown_service(self, request):
        merged = self.merge_request(request)
        request.service_type = merged.values["service_type"]
        request.field_sources = merged.field_sources

    def test_partial_patch_after_full_clear_keeps_unmentioned_leaves_protected(self):
        parent = "execution_conditions"
        request = self.new_request(execution_conditions={"wheels_locked": True, "access_restricted": True})
        self.apply_patch(request, execution_conditions=None)
        cleared = deepcopy(request.field_sources[parent])
        self.assertEqual(cleared, {"source": "structured", "revision": 2, "input_path": parent, "cleared": True})
        self.apply_patch(request, execution_conditions={"wheels_locked": False})
        facts = {"access_restricted": True, "details": "Учебные ворота"}
        result = self.merge_request(request, execution_conditions=facts)
        self.assertEqual(result.values[parent], {"wheels_locked": False, "access_restricted": None, "details": None})
        self.assertNotIn(parent, result.field_sources)
        self.assertEqual(result.field_sources[f"{parent}.wheels_locked"], {
            "source": "structured", "revision": 3, "input_path": f"{parent}.wheels_locked",
        })
        for leaf in facts:
            self.assertEqual(result.field_sources[f"{parent}.{leaf}"], cleared)
        self.assertEqual({c["field"] for c in result.conflicts}, {f"{parent}.{leaf}" for leaf in facts})
        replayed = merge_request_fields(
            result.values, result.field_sources,
            extracted({parent: facts}, revision=request.revision), revision=request.revision,
        )
        self.assertEqual(replayed, result)

    def test_repeated_partial_updates_retain_prior_clears_and_empty_object_is_a_no_op(self):
        parent = "execution_conditions"
        request = self.new_request(execution_conditions={"details": "Старый учебный ориентир"})
        self.apply_patch(request, execution_conditions=None)
        cleared = deepcopy(request.field_sources[parent])
        self.apply_patch(request, execution_conditions={})
        self.assertEqual(request.revision, 2)
        self.assertEqual(request.field_sources[parent], cleared)
        self.apply_patch(request, execution_conditions={"wheels_locked": False})
        self.apply_patch(request, execution_conditions={"wheels_locked": False})
        self.assertEqual(request.revision, 3)
        self.apply_patch(request, execution_conditions={"access_restricted": False})
        self.apply_patch(request, execution_conditions={"details": None})
        self.apply_patch(request, execution_conditions={})
        self.assertEqual(request.revision, 4)
        self.assertEqual(request.field_sources[f"{parent}.details"], cleared)
        self.assertEqual(request.field_sources[f"{parent}.wheels_locked"]["revision"], 3)
        self.assertEqual(request.field_sources[f"{parent}.access_restricted"]["revision"], 4)
        self.apply_patch(request, execution_conditions=None)
        self.apply_patch(request, execution_conditions=None)
        self.assertEqual(request.revision, 5)
        self.assertIsNone(request.execution_conditions)
        self.assertEqual(request.field_sources[parent], {**cleared, "revision": 5})
        self.assertFalse(any(path.startswith(f"{parent}.") for path in request.field_sources))

    def test_unknown_service_remains_until_explicit_patch_clears_it(self):
        unknown = "Учебная новая услуга"
        request = self.new_request(service_type=unknown)
        self.persist_unknown_service(request)
        self.apply_patch(request, raw_text="Уточнённая учебная заявка")
        self.assertEqual(request.field_sources["service_type"]["original_value"], unknown)
        self.apply_patch(request, service_type=None)
        self.assertEqual(request.field_sources["service_type"], {
            "source": "structured", "revision": 3, "input_path": "service_type", "cleared": True,
        })
        self.apply_patch(request, service_type=None)
        self.assertEqual(request.revision, 3)
        result = self.merge_request(request, service_type="towing")
        self.assertIsNone(result.values["service_type"])
        self.assertNotIn("original_value", result.field_sources["service_type"])

    def test_known_service_replaces_original_value_and_a_later_unknown_is_a_new_input(self):
        unknown = "Учебная новая услуга"
        for clear_first in (False, True):
            with self.subTest(clear_first=clear_first):
                request = self.new_request(service_type=unknown)
                self.persist_unknown_service(request)
                if clear_first:
                    self.apply_patch(request, service_type=None)
                self.apply_patch(request, service_type="towing")
                updated = self.merge_request(request)
                self.assertEqual(updated.values["service_type"], "towing")
                self.assertNotIn("original_value", updated.field_sources["service_type"])
                self.apply_patch(request, service_type=unknown)
                self.persist_unknown_service(request)
                self.assertIsNone(request.service_type)
                self.assertEqual(request.field_sources["service_type"], {
                    "source": "structured", "revision": request.revision, "input_path": "service_type",
                    "original_value": unknown,
                })
