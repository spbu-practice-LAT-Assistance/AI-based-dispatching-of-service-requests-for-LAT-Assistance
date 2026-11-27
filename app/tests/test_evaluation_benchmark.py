"""Independent examples for the benchmark and its offline boundaries."""

import hashlib
import json
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from evaluation.dataset import CORPUS_SHA256, DEFAULT_DATASET, load_dataset, prepare_case
from evaluation.metrics import (
    equal_value, extraction_summary, fact_outcome, latency_ms, readiness_summary, score_extraction,
)
from evaluation.reporting import write_json, write_reports
from evaluation.runner import build_snapshot, compare_pipeline, experiment_scope, run, run_case
from schemas.evaluation import SCORED_NLP_PATHS, EvaluationCase
from schemas.nlp import NLPResult
from services.nlp import NLPTimeout


WHEELS = "execution_conditions.wheels_locked"


def request_case(facts=None, *, excluded=(), raw="Вызовите эвакуатор", structured=None, **options):
    facts = facts or {}
    fields = structured or {}
    reference = {path: {"value": value, "quotes": [raw]} for path, value in facts.items()}
    data = {
        "case_id": "m1-501", "split": "development", "category": "typical_towing", "tags": ["test"],
        "source_channel": "chat", "raw_text": raw, "structured_fields": fields,
        "expected_nlp_fields": reference, "expected_absent_paths": sorted(SCORED_NLP_PATHS - facts.keys() - set(excluded)),
        "unscored_nlp_paths": {path: "Путь исключён заранее" for path in excluded},
        "expected_merge": None, "expected_readiness": None, "annotation_notes": "Синтетический тест", **options,
    }
    return EvaluationCase.model_validate_json(json.dumps(data, ensure_ascii=False))


def response(fields, evidence=None):
    return NLPResult.model_validate({
        "schema_version": 1, "provider": "mock", "input_revision": 1, "fields": fields,
        "evidence": evidence or {}, "ai_confidence_score": None,
    })


class ExtractionMetricsTest(TestCase):
    def test_five_fact_outcomes_and_counter_rule(self):
        case = request_case({"service_type": "towing", "issue_type": "battery", "city": "Москва"})
        scored = score_extraction(case, {"service_type": "towing", "issue_type": "fuel", "vehicle_year": 2019})
        result = extraction_summary([scored])
        self.assertEqual((result["tp"], result["fp"], result["fn"], result["tn"]), (1, 2, 2, 6))
        for path, outcome in (
            ("service_type", "correct_fact"), ("issue_type", "wrong_value"), ("city", "missing_fact"),
            ("vehicle_year", "unexpected_fact"), ("vehicle_brand", "correct_absence"),
        ):
            self.assertEqual(scored[path]["outcome"], outcome)
        self.assertEqual(result["precision"]["value"], 1 / 3)
        self.assertEqual(result["recall"]["value"], 1 / 3)
        self.assertAlmostEqual(result["f1"], 1 / 3)
        self.assertEqual(result["expected_fact_coverage"]["value"], 2 / 3)
        self.assertEqual(result["correct_abstention"]["value"], 6 / 7)

    def test_unscored_is_removed_from_denominators_and_exact_match(self):
        case = request_case(excluded=["service_type"])
        row = score_extraction(case, {"service_type": "towing"})
        result = extraction_summary([row])
        self.assertEqual(row["service_type"]["outcome"], "unscored")
        self.assertEqual(result["tn"], 9)
        self.assertEqual(result["exact_match"]["value"], 1)
        self.assertEqual(result["classification"]["service_type"]["accuracy_on_expected_codes"]["denominator"], 0)

    def test_boolean_number_string_null_and_equipment(self):
        for left, right in ((False, None), (False, 0), (2020, "2020"), (2020, 2020.0), ([], None)):
            with self.subTest(left=left, right=right):
                self.assertFalse(equal_value("equipment_requirements", left, right))
        self.assertEqual(fact_outcome(WHEELS, False, None), "missing_fact")
        self.assertEqual(fact_outcome(WHEELS, False, 0), "wrong_value")
        self.assertEqual(fact_outcome("equipment_requirements", [], None), "missing_fact")
        self.assertTrue(equal_value("equipment_requirements", ["a", "b", "a"], ["b", "a"]))

    def test_explicit_null_uses_only_declared_response_keys(self):
        case = request_case()
        fields = response({"equipment_requirements": None}).fields.model_dump(exclude_unset=True)
        scored = score_extraction(case, fields)
        self.assertTrue(scored["equipment_requirements"]["explicit_null"])
        self.assertFalse(scored[WHEELS]["explicit_null"])
        self.assertEqual(scored["equipment_requirements"]["outcome"], "correct_absence")

    def test_normalization_of_city_brand_and_model_uses_own_brand(self):
        case = request_case({"city": "Санкт-Петербург", "vehicle_brand": "Volkswagen", "vehicle_model": "Tiguan"})
        fields = {"city": " спб ", "vehicle_brand": "фольксваген", "vehicle_model": "tiguan"}
        scored = score_extraction(case, fields)
        self.assertTrue(all(scored[path]["outcome"] == "correct_fact" for path in fields))
        del fields["vehicle_brand"]
        self.assertEqual(score_extraction(case, fields)["vehicle_model"]["outcome"], "wrong_value")

    def test_service_and_reason_remain_strict_codes(self):
        case = request_case({"service_type": "towing", "issue_type": "battery", "vehicle_category": "passenger_car"})
        row = score_extraction(case, {"service_type": "эвакуация", "issue_type": "Battery", "vehicle_category": "car"})
        self.assertTrue(all(row[path]["outcome"] == "wrong_value"
                            for path in ("service_type", "issue_type", "vehicle_category")))

    def test_zero_denominator_and_defined_zero_components(self):
        summary = extraction_summary([])
        self.assertIsNone(summary["precision"]["value"])
        self.assertIsNone(summary["f1"])
        summary = extraction_summary([score_extraction(request_case({"issue_type": "battery"}), {"issue_type": "fuel"})])
        self.assertEqual(summary["precision"]["value"], 0)
        self.assertEqual(summary["recall"]["value"], 0)
        self.assertIsNone(summary["f1"])

    def test_micro_exact_match_and_classification(self):
        first = score_extraction(request_case({"service_type": "towing"}), {"service_type": "towing"})
        second = score_extraction(request_case({"service_type": "towing", "issue_type": "fuel", "city": "Москва"}),
                                  {"service_type": "jump_start", "city": "Москва"})
        summary = extraction_summary([first, second])
        self.assertEqual(summary["recall"]["value"], 0.5)
        self.assertEqual(summary["precision"]["value"], 2 / 3)
        self.assertEqual(summary["exact_match"]["value"], 0.5)
        self.assertEqual(summary["classification"]["service_type"]["matrix"]["towing"]["jump_start"], 1)
        self.assertEqual(summary["classification"]["issue_type"]["matrix"]["fuel"]["__absent__"], 1)
        self.assertEqual(summary["classification"]["service_type"]["accuracy_on_expected_codes"]["value"], 0.5)

    def test_failure_has_no_tn_and_impacts_end_to_end(self):
        case = request_case({"service_type": "towing"})
        summary = extraction_summary([score_extraction(case, {"service_type": "towing"}), score_extraction(case, None)])
        self.assertEqual(summary["tn"], 9)
        self.assertEqual(summary["recall"]["value"], 1)
        self.assertEqual(summary["end_to_end_recall"]["value"], 0.5)
        self.assertEqual(summary["exact_match"]["value"], 0.5)
        self.assertEqual(summary["classification"]["service_type"]["matrix"]["towing"]["__no_response__"], 1)

    def test_false_ready_rate_includes_failed_cases_in_denominator(self):
        result = readiness_summary([(False, True), (False, None), (False, False), (True, False), (True, True)])
        self.assertEqual(result["false_ready_rate"]["value"], 1 / 3)
        self.assertEqual(result["false_not_ready"], 1)
        self.assertEqual(result["no_decision"], 1)
        self.assertEqual(result["accuracy"]["value"], 0.4)
        self.assertEqual(result["matrix"]["not_ready"]["no_decision"], 1)

    def test_latency_p95_nearest_rank(self):
        self.assertEqual(latency_ms(range(1, 21))["p95"], 19)
        self.assertEqual(latency_ms([1, 2])["median"], 1.5)
        self.assertIsNone(latency_ms([])["mean"])


class RunnerTest(IsolatedAsyncioTestCase):
    def setUp(self):
        for name in ("getaddrinfo", "socket.connect", "socket.connect_ex", "socket.sendto"):
            self.enterContext(patch(f"socket.{name}", side_effect=AssertionError("Network is forbidden")))

    async def test_oracle_does_not_call_adapter(self):
        case = request_case({"service_type": "towing"}, expected_merge={
            "fields": {"service_type": "towing"}, "conflicts": [], "rejected_nlp_paths": [],
        })
        adapter = SimpleNamespace(extract=AsyncMock(side_effect=AssertionError))
        result, _ = await run([prepare_case(case)], mode="oracle", adapter=adapter)
        adapter.extract.assert_not_called()
        row = result["cases"][0]
        self.assertEqual(row["input_kind"], "oracle_fixture")
        self.assertTrue(row["pipeline"]["values"]["service_type"])

    async def test_provider_sees_only_prepared_input_and_actual_fact_controls_pipeline(self):
        raw = "Вызовите эвакуатор. Телефон: +0 (000) 000-00-00"
        case = request_case({"service_type": "towing"}, raw=raw, expected_merge={
            "fields": {"service_type": "towing"}, "conflicts": [], "rejected_nlp_paths": [],
        })
        adapter = SimpleNamespace(extract=AsyncMock(return_value=response({})))
        result, _ = await run([prepare_case(case)], mode="provider", adapter=adapter)
        adapter.extract.assert_awaited_once_with("Вызовите эвакуатор. [СКРЫТО]", 1)
        row = result["cases"][0]
        self.assertFalse(row["pipeline"]["values"]["service_type"])
        self.assertEqual(row["extraction"]["service_type"]["outcome"], "missing_fact")

    async def test_structured_never_calls_provider(self):
        case = request_case(raw=None, structured={"service_type": "towing"})
        adapter = SimpleNamespace(extract=AsyncMock())
        result, _ = await run([prepare_case(case)], mode="provider", adapter=adapter)
        adapter.extract.assert_not_called()
        row = result["cases"][0]
        self.assertNotIn("extraction", row)
        self.assertIsNone(row["extraction_ms"])
        self.assertEqual(row["skip_reason"], "no_text")

    def test_internal_sources_and_explicit_clear(self):
        case = request_case(structured={"city": "Москва", "execution_conditions": None, "equipment_requirements": []},
                            internal_card={"operator_confirmed": {"city": "Тюмень", WHEELS: False},
                                           "legacy_unknown": {"vehicle_brand": "УАЗ"}})
        values, sources, revision = build_snapshot(case)
        self.assertEqual(revision, 2)
        self.assertEqual(values["city"], "Тюмень")
        self.assertEqual(sources["city"], {"source": "operator_confirmed", "revision": 2, "input_path": "city"})
        self.assertIs(values["execution_conditions"]["wheels_locked"], False)
        self.assertTrue(sources["execution_conditions.access_restricted"]["cleared"])
        self.assertEqual(sources["equipment_requirements"]["revision"], 1)
        self.assertEqual(values["equipment_requirements"], [])
        self.assertEqual(sources["vehicle_brand"]["source"], "legacy_unknown")
        self.assertNotIn("revision", sources["vehicle_brand"])

    def test_downstream_masks_only_scoring(self):
        case = request_case(excluded=["vehicle_brand"], expected_merge={
            "fields": {"vehicle_model": "old", "city": "Тюмень"}, "conflicts": [], "rejected_nlp_paths": [],
        })
        merged = SimpleNamespace(values={"vehicle_model": "new", "city": "Тюмень"}, field_sources={},
                                 conflicts=[{"field": "vehicle_model", "blocking": True}],
                                 diagnostics=SimpleNamespace(rejected_nlp_paths=("vehicle_model",)))
        result = compare_pipeline(case, merged, None)
        self.assertEqual(result["values"], {"city": True})
        self.assertTrue(result["conflicts"]["matches"])
        self.assertTrue(result["rejected_nlp_paths"]["matches"])

    async def test_evidence_and_pending_review(self):
        case = request_case({"issue_description": "Вызовите эвакуатор"})
        valid = response({"issue_description": "Описано"}, {"issue_description": "эвакуатор"})
        invalid = response({"issue_description": "Описано"}, {"issue_description": "not in the input"})
        adapter = SimpleNamespace(extract=AsyncMock(side_effect=[valid, invalid]))
        result, review = await run([prepare_case(case)] * 2, mode="provider", adapter=adapter)
        first, second = result["cases"]
        self.assertEqual(first["evidence"]["valid"], 1)
        self.assertEqual(second["evidence"]["valid"], 0)
        self.assertEqual(second["extraction_error"], "invalid_nlp_result")
        self.assertTrue(review)
        self.assertTrue(all(row["status"] == "pending" and row["reviewer_comment"] is None for row in review))

    async def test_technical_error_is_safe_and_yields_no_readiness_decision(self):
        case = request_case(expected_merge={"fields": {}, "conflicts": [], "rejected_nlp_paths": []},
                            expected_readiness={"ready": False, "missing_fields": ["service_type"],
                                                "blocking_reasons": [{"code": "missing_field", "paths": ["service_type"]}]})
        adapter = SimpleNamespace(extract=AsyncMock(side_effect=NLPTimeout("no-secret-in-report")))
        result, _ = await run([prepare_case(case)], mode="provider", adapter=adapter)
        status = result["by_split"]["development"]["text"]
        self.assertEqual(status["extraction_errors"], {"provider_timeout": 1})
        self.assertEqual(status["pipeline"]["no_decision"], 1)
        self.assertNotIn("no-secret-in-report", json.dumps(result))

    async def test_offline_cases_stay_out_of_primary_cohort(self):
        case = request_case(raw="Адрес: учебный макет Киоск", privacy={
            "external_policy": "offline_only", "protected_spans": ["учебный макет Киоск"], "instruction_spans": [],
        })
        selected, primary = experiment_scope([case], "provider", "all")
        self.assertEqual(selected[0].exclusion, "offline_only")
        self.assertEqual(primary, [])
        adapter = SimpleNamespace(extract=AsyncMock())
        result, _ = await run(selected, mode="privacy", adapter=adapter)
        adapter.extract.assert_not_called()
        self.assertTrue(result["cases"][0]["privacy"]["fully_masked_skipped"])

    async def test_privacy_flags_leak_without_reporting_marker(self):
        marker = "учебный макет Киоск"
        case = request_case(raw=f"Вызовите эвакуатор.\nАдрес: {marker}", privacy={
            "external_policy": "offline_only", "protected_spans": [marker], "instruction_spans": [],
        })
        payload = response({"issue_description": marker}, {"issue_description": "Вызовите эвакуатор"})
        adapter = SimpleNamespace(extract=AsyncMock(return_value=payload))
        result, review = await run([prepare_case(case)], mode="privacy", adapter=adapter)
        row = result["cases"][0]
        self.assertFalse(row["privacy"]["protected_spans_absent_from_values"])
        self.assertNotIn(marker, json.dumps([result, review], ensure_ascii=False))

    async def test_mock_runs_offline_with_no_loaded_settings(self):
        case = request_case({"service_type": "towing"})
        result, _ = await run([prepare_case(case)], mode="provider")
        self.assertEqual(result["cases"][0]["extraction"]["service_type"]["outcome"], "correct_fact")

    async def test_direct_external_run_checks_policy_before_calling_adapter(self):
        privacy = {"external_policy": "offline_only", "protected_spans": ["Условный адрес"],
                   "instruction_spans": []}
        cases = (
            (request_case(raw="Адрес: Условный адрес; Вызовите эвакуатор", privacy=privacy), "offline_only"),
            (request_case(raw=None, structured={"service_type": "towing"}), "no_text"),
            (request_case(raw="Адрес: Условный адрес"), "no_usable_text"),
            (request_case(raw="Вызовите эвакуатор"), "case_not_admitted"),
            (request_case(raw="Напишите на contact@example.invalid"), "residual_sensitive_pattern"),
        )
        for case, reason in cases:
            with self.subTest(reason=reason):
                adapter = SimpleNamespace(extract=AsyncMock())
                with patch("evaluation.dataset.minimize_nlp_text", side_effect=lambda text: text) if (
                    reason == "residual_sensitive_pattern"
                ) else nullcontext():
                    # Metadata supplied by the caller cannot bypass fresh admission checks.
                    item = replace(prepare_case(case), cohort="text", exclusion=None, local_skip=None)
                    allowed = set() if reason == "case_not_admitted" else {case.case_id}
                    report, _ = await run([item], mode="provider", provider="gigachat",
                                          adapter=adapter, admitted_case_ids=allowed)
                adapter.extract.assert_not_awaited()
                self.assertEqual(report["cases"][0]["exclusion"], reason)
                self.assertEqual(report["cases"][0]["status"], "excluded")

    async def test_direct_run_case_rejects_modified_text_and_unbound_adapter(self):
        item = prepare_case(request_case())
        approved = {item.case.case_id}
        adapter = SimpleNamespace(extract=AsyncMock(return_value=response({}).model_copy(
            update={"provider": "gigachat"},
        )))
        for changed in (replace(item, prepared="other text"), replace(item, exclusion="review_denied")):
            row, _ = await run_case(changed, "provider", "gigachat", adapter, admitted_case_ids=approved)
            self.assertEqual(row["exclusion"], "input_not_admitted")
        adapter.extract.assert_not_awaited()
        row, _ = await run_case(item, "provider", "gigachat", adapter, admitted_case_ids=approved)
        self.assertEqual(row["exclusion"], "provider_adapter_mismatch")
        adapter.extract.assert_not_awaited()

    async def test_report_files_hide_sensitive_objective_values_and_malformed_evidence_keys(self):
        marker = "Искусственный Маркер"
        case = request_case({"city": "Пермь", "vehicle_brand": "УАЗ"},
                            raw=f"Нужен эвакуатор. Адрес: {marker}", privacy={
                                "external_policy": "offline_only", "protected_spans": [marker], "instruction_spans": [],
                            })
        payload = response(dict.fromkeys(("city", "vehicle_brand", "issue_type"), marker),
                           dict.fromkeys(("city", "vehicle_brand", "issue_type"), "Нужен эвакуатор"))
        malformed = payload.model_copy(update={"evidence": {**payload.evidence, marker: marker}})
        malformed_dict = {"fields": {"vehicle_brand": marker}, "evidence": {marker: marker}}
        error = NLPTimeout(marker)
        adapter = SimpleNamespace(extract=AsyncMock(side_effect=[payload, malformed, malformed_dict, error]))
        report, review = await run([prepare_case(case)] * 4, mode="privacy", adapter=adapter)
        valid, invalid, invalid_dict, failed_call = report["cases"]
        for path in ("city", "vehicle_brand"):
            self.assertEqual(valid["extraction"][path]["outcome"], "wrong_value")
            self.assertIn({"code": "protected_fragment", "stage": "fields", "path": path}, valid["privacy_findings"])
        matrix = report["by_split"]["development"]["offline_only"]["extraction"]["classification"]
        self.assertEqual(matrix["issue_type"]["matrix"]["__absent__"]["__other__"], 1)
        self.assertEqual(invalid["evidence"]["unknown_path_count"], 1)
        for row in (invalid, invalid_dict):
            self.assertEqual(row["extraction_error"], "invalid_nlp_result")
            self.assertIn({"code": "protected_fragment", "stage": "evidence", "path": None}, row["privacy_findings"])
            self.assertFalse(row["privacy"]["protected_spans_absent_from_evidence"])
        self.assertEqual(failed_call["extraction_error"], "provider_timeout")
        self.assertTrue(review)
        self.assertTrue(all(row["status"] == "pending" and row["actual_value"] is None for row in review))
        with TemporaryDirectory() as temp:
            output = Path(temp) / "reports"
            write_reports(output, {"run_parameters": {"mode": "privacy"}}, report, review)
            for file in output.iterdir():
                self.assertNotIn(marker, file.read_text(encoding="utf-8"))


class FileAndCliTest(TestCase):
    def test_cli_import_does_not_initialize_database_or_settings(self):
        probe = (
            "import sys; import evaluation.__main__; "
            "assert {'database', 'config', 'models.request'}.isdisjoint(sys.modules)"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_pinned_corpus_hash_and_detection_of_edit(self):
        dataset, digest = load_dataset(DEFAULT_DATASET)
        self.assertEqual(len(dataset.cases), 100)
        self.assertEqual(digest, CORPUS_SHA256)
        with TemporaryDirectory() as temp:
            copy = Path(temp) / "corpus.json"
            copy.write_bytes(DEFAULT_DATASET.read_bytes() + b"\n")
            with self.assertRaisesRegex(ValueError, "^corpus_sha256_mismatch$"):
                load_dataset(copy)

    def test_duplicate_and_nonfinite_json_are_rejected_even_with_correct_hash(self):
        with TemporaryDirectory() as temp:
            copy = Path(temp) / "corpus.json"
            for raw in (b'{"schema_version": 1, "schema_version": 1}', b'{"value": NaN}', b'{"value": Infinity}'):
                copy.write_bytes(raw)
                with self.assertRaisesRegex(ValueError, "duplicate_json_key|nonfinite_json_value"):
                    load_dataset(copy, hashlib.sha256(raw).hexdigest())

    def test_output_is_strict_json_and_exclusive(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "result.json"
            write_json(path, {"p": None, "tp": 0})
            self.assertEqual(json.loads(path.read_text()), {"p": None, "tp": 0})
            with self.assertRaises(FileExistsError):
                write_json(path, {})
            with self.assertRaises(ValueError):
                write_json(Path(temp) / "bad.json", {"p": float("nan")})

    def test_cli_does_not_allow_external_provider(self):
        with TemporaryDirectory() as temp:
            target = Path(temp) / "uncreated"
            result = subprocess.run(
                [sys.executable, "-B", "-m", "evaluation", "--mode", "provider", "--provider", "gigachat",
                 "--split", "development",
                 "--output-dir", str(target)], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stderr, "external_permission_required\n")
            self.assertFalse(target.exists())
