"""Offline checks on matched cohorts without temporary provider artifacts."""

import unittest

from build_evaluation_comparison import (
    check_safe, comparison_metrics, match_rows, verify_prefix, verify_report,
)
from evaluation.admission import read_json
from evaluation.dataset import DEFAULT_DATASET, ROOT, load_dataset


RESULTS = ROOT / "docs/module1/evaluation-results"


class EvaluationComparisonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data, cls.digest = load_dataset(DEFAULT_DATASET)
        cls.cases = {case.case_id: case for case in data.cases}
        cls.protected = tuple(span.casefold() for case in data.cases if case.privacy
                              for span in case.privacy.protected_spans)
        cls.comparison, _ = read_json(RESULTS / "comparison.json")

    def test_matched_evaluation_keeps_every_failure_and_recalculates_mock(self):
        ev = self.comparison["evaluation"]
        mock = read_json(RESULTS / "mock-evaluation/report.json")[0]
        giga = read_json(RESULTS / "gigachat-evaluation/report.json")[0]
        ids = ev["case_ids"]
        self.assertEqual(len(ids), 16)
        self.assertEqual(ev["coverage"]["denominator"], 58)
        self.assertEqual(ids, [row["case_id"] for row in giga["cases"]])
        for name, report, counts in (("mock", mock, (20, 0, 38, 102)), ("gigachat", giga, (27, 7, 12, 68))):
            recomputed = comparison_metrics(match_rows(report["cases"], ids, "evaluation"))
            self.assertEqual(recomputed, ev["metrics"][name])
            self.assertEqual(tuple(recomputed["extraction"][key] for key in ("tp", "fp", "fn", "tn")), counts)
            self.assertEqual(recomputed["extraction"]["exact_match"]["denominator"], 16)
        pipeline = ev["metrics"]["gigachat"]["pipeline"]
        self.assertEqual(pipeline["matrix"]["not_ready"]["no_decision"], 1)
        self.assertEqual(pipeline["no_decision"], 5)
        self.assertEqual(ev["metrics"]["gigachat"]["extraction"]["end_to_end_recall"]["denominator"], 58)
        self.assertEqual(ev["giga_original_execution"]["not_executed"], 42)

    def test_development_and_full_mock_are_separate(self):
        dev = self.comparison["development"]
        self.assertEqual(dev["giga_completeness"], "complete")
        self.assertEqual(dev["coverage"]["denominator"], 23)
        self.assertEqual(dev["metrics"]["gigachat"]["execution"]["technical_errors"], 7)
        self.assertEqual(self.comparison["mock_full_evaluation"]["metrics"]["execution"]["completed"], 58)

    def test_archived_exports_validate_without_the_original_directory(self):
        for split, review_count in (("development", 51), ("evaluation", 44)):
            report, review, _ = verify_report(RESULTS / f"gigachat-{split}", self.cases, self.digest, self.protected)
            self.assertEqual(report["metadata"]["run_parameters"]["split"], split)
            self.assertEqual(len(review), review_count)
            self.assertTrue(all(row["status"] == "pending" for row in review))

    def test_match_rejects_missing_duplicate_and_wrong_split(self):
        row = {"case_id": "sample", "cohort": "text", "split": "development"}
        for rows, ids, split in (
            ([row, row], ["sample"], "development"),
            ([row], ["sample", "sample"], "development"),
            ([row], ["other"], "development"),
            ([row], ["sample"], "evaluation"),
        ):
            with self.subTest(ids=ids, split=split), self.assertRaises(ValueError):
                match_rows(rows, ids, split)

    def test_resume_verifier_requires_unchanged_prior_entries(self):
        original = {"case_ids": ["a", "b"], "identity": "fixture", "entries": {"a": {"number": 1}}}
        verify_prefix(original, {**original, "entries": {"a": {"number": 1}, "b": {"number": 2}}})
        with self.assertRaisesRegex(ValueError, "completed attempts changed"):
            verify_prefix(original, {**original, "entries": {"a": {"number": 2}, "b": {"number": 2}}})

    def test_artifact_safety_checks_keys_and_values(self):
        for forbidden in (
            {"authorization": "fixture"}, {"quote": "contact@example.invalid"},
            {"nested": ["synthetic-fixture"]}, {"key": "-----BEGIN CERTIFICATE-----"},
        ):
            with self.assertRaises(ValueError):
                check_safe(forbidden, ("synthetic-fixture",))
        check_safe({"diagnostic": "sensitive_data", "case_id": "m1-026"}, ())
