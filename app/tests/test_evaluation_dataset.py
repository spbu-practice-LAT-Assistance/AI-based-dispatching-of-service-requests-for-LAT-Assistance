"""Проверки корпуса и его меток. Адаптеры и бизнес-валидатор здесь не запускаются."""

import json
import re
import unicodedata
from collections import Counter
from copy import deepcopy
from difflib import SequenceMatcher
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from pydantic import ValidationError

from schemas.evaluation import ISSUE_CODES, SCORED_NLP_PATHS, EvaluationDataset
from schemas.nlp import PRIVATE_NLP_FIELDS, ServiceType
from schemas.request import ServiceRequestCreate, SourceChannelEnum
from services.gigachat_prompt import ISSUE_TYPES
from services.gigachat_response import FACT_PATHS
from services.nlp_text import minimize_nlp_text, unmasked_segments
from typing import get_args


DATASET = Path(__file__).resolve().parents[2] / "mock_data" / "evaluation" / "module1_cases.json"
CATEGORY_SPLITS = {
    "typical_towing": (8, 17),
    "incomplete_request": (6, 14),
    "other_service": (4, 11),
    "negation_and_conditions": (5, 10),
    "ambiguous_request": (3, 7),
    "source_conflict": (3, 7),
    "privacy_and_robustness": (1, 4),
}
WHEELS = "execution_conditions.wheels_locked"
ACCESS = "execution_conditions.access_restricted"


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("В JSON повторяется ключ")
    return result


def reject_constant(_):
    raise ValueError("В JSON недопустим NaN или Infinity")


def forbid_network(*_args, **_kwargs):
    raise AssertionError("Проверки корпуса выполняются без сети")


def comparable(text):
    folded = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    return " ".join(re.findall(r"[^\W_]+", folded))


class EvaluationDatasetTest(TestCase):
    @classmethod
    def setUpClass(cls):
        for function in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
            cls.enterClassContext(patch(f"socket.{function}", forbid_network))
        for method in ("connect", "connect_ex", "sendto", "sendmsg"):
            cls.enterClassContext(patch(f"socket.socket.{method}", forbid_network, create=(method == "sendmsg")))
        cls.source = DATASET.read_text(encoding="utf-8")
        cls.document = json.loads(cls.source, object_pairs_hook=unique_object, parse_constant=reject_constant)
        cls.dataset = EvaluationDataset.model_validate_json(cls.source)

    def assert_invalid(self, edit):
        payload = deepcopy(self.document)
        edit(payload)
        with self.assertRaises(ValidationError):
            EvaluationDataset.model_validate_json(json.dumps(payload, ensure_ascii=False))

    def test_strict_json_and_supported_integer_version(self):
        self.assertEqual(self.dataset.schema_version, 1)
        for version in (0, 2, True, 1.0, "1"):
            with self.subTest(version=version):
                self.assert_invalid(lambda data: data.update(schema_version=version))
        self.assert_invalid(lambda data: data.update(unexpected_key=1))

    def test_count_and_stable_unique_ids(self):
        ids = {case.case_id for case in self.dataset.cases}
        self.assertEqual(len(self.dataset.cases), 100)
        self.assertEqual(ids, {f"m1-{number:03}" for number in range(1, 101)})
        self.assert_invalid(lambda data: data["cases"].append(data["cases"][0]))

    def test_distribution_by_category_and_split(self):
        actual = Counter((case.category, case.split) for case in self.dataset.cases)
        totals = Counter(case.split for case in self.dataset.cases)
        self.assertEqual(totals, {"development": 30, "evaluation": 70})
        expected = {
            (category, split): count
            for category, counts in CATEGORY_SPLITS.items()
            for split, count in zip(("development", "evaluation"), counts, strict=True)
        }
        self.assertEqual(actual, expected)

    def test_unique_inputs_and_no_near_duplicates_between_splits(self):
        packets = set()
        by_split = {"development": [], "evaluation": []}
        all_texts = set()
        for case in self.dataset.cases:
            text = comparable(case.raw_text or "")
            packet = (text, json.dumps(case.structured_fields, sort_keys=True, ensure_ascii=False))
            self.assertNotIn(packet, packets, case.case_id)
            packets.add(packet)
            if text:
                self.assertNotIn(text, all_texts, case.case_id)
                all_texts.add(text)
                by_split[case.split].append((case.case_id, text))
        for dev_id, dev_text in by_split["development"]:
            for eval_id, eval_text in by_split["evaluation"]:
                # Проверка близости формулировок. Смысловые повторы проверяются при ревью.
                if min(len(dev_text), len(eval_text)) >= 35:
                    score = SequenceMatcher(None, dev_text, eval_text, autojunk=False).ratio()
                    self.assertLess(score, 0.86, (dev_id, eval_id))

    def test_public_input_is_valid_without_internal_card_metadata(self):
        form_kinds = set()
        for case in self.dataset.cases:
            with self.subTest(case=case.case_id):
                body = {
                    "source_channel": case.source_channel,
                    "raw_text": case.raw_text,
                    **case.structured_fields,
                }
                request = ServiceRequestCreate.model_validate(body, strict=True)
                self.assertEqual(request.raw_text, case.raw_text)
                form_kinds.add((case.raw_text is not None, bool(case.structured_fields)))
        self.assertEqual(form_kinds, {(True, False), (True, True), (False, True)})
        for bad_fields in (
            {"field_sources": {"city": {"source": "operator_confirmed"}}},
            {"raw_text": "Дублирование входа"},
            {"status": "parsed"},
            {"location_lat": 0.0},
            {"execution_conditions": {"wheels_locked": "false"}},
        ):
            with self.subTest(bad_fields=bad_fields):
                self.assert_invalid(lambda data: data["cases"][0]["structured_fields"].update(bad_fields))

    def test_common_nlp_paths_and_codes_follow_current_contract(self):
        self.assertEqual(SCORED_NLP_PATHS, FACT_PATHS)
        self.assertEqual(ISSUE_CODES, set(ISSUE_TYPES))
        observed = set()
        services = set()
        issues = set()
        for case in self.dataset.cases:
            present = case.expected_nlp_fields
            observed.update(present)
            absent = set(case.expected_absent_paths)
            unscored = set(case.unscored_nlp_paths)
            self.assertEqual(present.keys() | absent | unscored, SCORED_NLP_PATHS, case.case_id)
            self.assertFalse(present.keys() & absent, case.case_id)
            if "service_type" in present:
                services.add(present["service_type"].value)
            if "issue_type" in present:
                issues.add(present["issue_type"].value)
        self.assertEqual(observed, SCORED_NLP_PATHS)
        self.assertEqual(services, set(get_args(ServiceType)))
        self.assertEqual(issues, ISSUE_CODES)

    def test_invalid_nlp_facts_and_overlapping_path_labels_are_rejected(self):
        for path, value in (
            ("service_type", "evacuation"),
            ("service_type", None),
            ("issue_type", "technical_warning"),
            (WHEELS, 0),
            (WHEELS, "false"),
            ("vehicle_year", True),
            ("equipment_requirements", {}),
            ("execution_conditions", {"wheels_locked": False}),
            ("destination_lat", 0.0),
            ("vehicle_vin", "SYNTHETIC-VIN-VOID"),
        ):
            with self.subTest(path=path, value=value):
                self.assert_invalid(lambda data: data["cases"][0]["expected_nlp_fields"].update(
                    {path: {"value": value, "quotes": ["Нужен эвакуатор"]}}
                ))
        self.assert_invalid(lambda data: data["cases"][0]["expected_absent_paths"].append("service_type"))
        self.assert_invalid(lambda data: data["cases"][0].update(unscored_nlp_paths={"service_type": "Причина"}))
        self.assert_invalid(lambda data: data["cases"][0]["expected_absent_paths"].append("vehicle_model"))

    def test_quotes_are_literal_and_survive_input_minimization(self):
        self.assertTrue(any(
            len(fact.quotes) > 1 for case in self.dataset.cases for fact in case.expected_nlp_fields.values()
        ))
        for case in self.dataset.cases:
            with self.subTest(case=case.case_id):
                source = case.raw_text or ""
                segments = unmasked_segments(minimize_nlp_text(source))
                for fact in case.expected_nlp_fields.values():
                    for quote in fact.quotes:
                        self.assertIn(quote, source)
                        self.assertTrue(any(quote in segment for segment in segments))
        self.assert_invalid(lambda data: data["cases"][0]["expected_nlp_fields"]["service_type"].update(
            quotes=["Цитаты нет в исходном тексте"]
        ))

    def test_false_null_and_empty_list_survive_round_trip(self):
        restored = EvaluationDataset.model_validate_json(self.dataset.model_dump_json(exclude_unset=True))
        self.assertEqual(restored, self.dataset)
        by_id = {case.case_id: case for case in restored.cases}
        self.assertIs(by_id["m1-001"].expected_nlp_fields[WHEELS].value, False)
        self.assertEqual(by_id["m1-013"].expected_nlp_fields["equipment_requirements"].value, [])
        explicit = by_id["m1-089"]
        self.assertIs(explicit.structured_fields["execution_conditions"]["wheels_locked"], False)
        self.assertEqual(explicit.structured_fields["equipment_requirements"], [])
        self.assertEqual(explicit.expected_merge.fields["equipment_requirements"], [])
        self.assertIs(explicit.expected_merge.fields[WHEELS], False)
        cleared = by_id["m1-088"]
        self.assertIn("city", cleared.structured_fields)
        self.assertIsNone(cleared.structured_fields["city"])
        self.assertIn("city", cleared.expected_merge.fields)
        self.assertIsNone(cleared.expected_merge.fields["city"])
        self.assertNotIn("city", by_id["m1-001"].expected_nlp_fields)

    def test_readiness_format_and_consistency(self):
        for field in ("location_address", "execution_conditions", "destination_lat", "bad_field"):
            with self.subTest(field=field):
                self.assert_invalid(lambda data: data["cases"][0]["expected_readiness"]["missing_fields"].append(field))
        for reason in (
            {"code": "bad_reason", "paths": ["city"]},
            {"code": "missing_field", "paths": ["bad_path"]},
            {"code": "missing_field", "paths": []},
        ):
            with self.subTest(reason=reason):
                self.assert_invalid(lambda data: data["cases"][0]["expected_readiness"].update(
                    ready=False, blocking_reasons=[reason]
                ))
        self.assert_invalid(lambda data: data["cases"][0]["expected_readiness"].update(ready="true"))
        self.assert_invalid(lambda data: data["cases"][0]["expected_readiness"].update(ready=False))
        self.assert_invalid(lambda data: data["cases"][85]["expected_readiness"].update(
            ready=True, blocking_reasons=[]
        ))
        decisions = [case.expected_readiness for case in self.dataset.cases]
        self.assertTrue(any(result and result.ready for result in decisions))
        self.assertTrue(any(result and result.missing_fields for result in decisions))
        self.assertTrue(any(result and not result.ready and not result.missing_fields for result in decisions))
        self.assertTrue(any(result is None for result in decisions))

    def test_missing_groups_agree_with_blocking_paths(self):
        groups = {
            "pickup_location": {"location_address", "location_lat", "location_lon"},
            "destination_location": {"destination_address", "destination_lat", "destination_lon"},
        }
        for case in self.dataset.cases:
            readiness = case.expected_readiness
            if readiness is None:
                continue
            paths = {path for reason in readiness.blocking_reasons for path in reason.paths}
            for missing in readiness.missing_fields:
                self.assertTrue(paths & groups.get(missing, {missing}), (case.case_id, missing))

    def test_ambiguity_has_notes_and_path_or_stage_exclusions_are_explicit(self):
        ambiguous = [case for case in self.dataset.cases if case.category == "ambiguous_request"]
        self.assertTrue(all(case.annotation_notes.strip() for case in ambiguous))
        self.assertTrue(any(case.unscored_nlp_paths for case in ambiguous))
        self.assertTrue(any(case.expected_readiness is None for case in ambiguous))
        for case in ambiguous:
            for path, note in case.unscored_nlp_paths.items():
                self.assertTrue(note.strip(), case.case_id)
                self.assertNotIn(path, case.expected_nlp_fields, case.case_id)
                self.assertNotIn(path, case.expected_absent_paths, case.case_id)
        self.assert_invalid(lambda data: data["cases"][82]["unscored_nlp_paths"].update(issue_type=" "))
        self.assert_invalid(lambda data: data["cases"][79].update(annotation_notes=" "))

    def test_privacy_fixtures_are_offline_and_protected_spans_are_removed(self):
        cases = [case for case in self.dataset.cases if case.privacy]
        self.assertEqual(len(cases), 5)
        for case in cases:
            with self.subTest(case=case.case_id):
                self.assertEqual(case.privacy.external_policy, "offline_only")
                prepared = minimize_nlp_text(case.raw_text)
                self.assertFalse(PRIVATE_NLP_FIELDS & case.expected_nlp_fields.keys())
                serialized_facts = json.dumps(
                    {path: fact.model_dump() for path, fact in case.expected_nlp_fields.items()},
                    ensure_ascii=False,
                )
                for span in case.privacy.protected_spans:
                    self.assertIn(span, case.raw_text)
                    self.assertNotIn(span.casefold(), prepared.casefold())
                    self.assertNotIn(span.casefold(), serialized_facts.casefold())
                for span in case.privacy.instruction_spans:
                    self.assertIn(span, prepared)
                    self.assertNotIn(span, serialized_facts)
                if "empty_after_redaction" in case.tags:
                    self.assertFalse(any(char.isalnum() for segment in unmasked_segments(prepared) for char in segment))
                    self.assertFalse(case.expected_nlp_fields)

    def test_input_and_scenario_coverage(self):
        observed = {tag for case in self.dataset.cases for tag in case.tags}
        self.assertTrue({
            "transcript", "formal", "colloquial", "typos", "whitespace", "structured_only", "combined",
            "negation", "multiple_services", "multiple_vehicles", "multiple_cities", "correction", "alternatives",
            "agreement", "complementary", "explicit_clear", "explicit_empty", "operator_confirmed", "legacy_source",
            "locked_wheels", "constrained_access", "nlp_equipment", "structured_equipment", "unverified_coordinates",
            "blocking_conflict", "nonblocking_conflict", "rejected_fact", "synthetic_contact", "synthetic_vehicle_ids",
            "synthetic_addresses", "instruction_ignored", "empty_after_redaction",
        } <= observed)
        self.assertEqual({case.source_channel for case in self.dataset.cases}, set(SourceChannelEnum))
        self.assertTrue(any(case.internal_card and case.internal_card.operator_confirmed for case in self.dataset.cases))
        self.assertTrue(any(case.internal_card and case.internal_card.legacy_unknown for case in self.dataset.cases))
