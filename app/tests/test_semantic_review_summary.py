"""Independent summary expectations and offline checks on the semantic exports."""

from hashlib import sha256
import unittest

from evaluation.admission import read_json
from import_semantic_review import (
    DECISIONS, RESULTS, SUMMARY, aggregate, encoded, local_context, summarize,
)


class SemanticSummaryTest(unittest.TestCase):
    def test_small_aggregation_keeps_kinds_datasets_and_approval_modes_separate(self):
        seed = {"dataset": "mock-development", "kind": "evidence", "semantic_category": "sufficient",
                "path": "city", "issue_tag": "none", "approval_mode": "bulk_approval",
                "needs_attention": False, "disputed": False}
        rows = [
            seed,
            {**seed, "dataset": "privacy", "semantic_category": "contradicted", "issue_tag": "privacy_instruction",
             "approval_mode": "individual_confirmation", "needs_attention": True, "disputed": True},
            {**seed, "kind": "free_text", "path": "issue_description", "semantic_category": "omitted"},
        ]
        out = aggregate(rows, "fixture", {})
        self.assertEqual(out["total"], 3)
        self.assertEqual(out["by_kind"]["evidence"]["categories"]["sufficient"],
                         {"numerator": 1, "denominator": 2, "value": 0.5})
        self.assertEqual(out["by_kind"]["card_free_text"]["categories"]["omitted"],
                         {"numerator": 0, "denominator": 0, "value": None})
        self.assertEqual(out["by_dataset"]["privacy"]["by_kind"]["evidence"]["categories"]["contradicted"],
                         {"numerator": 1, "denominator": 1, "value": 1.0})
        self.assertEqual(out["by_approval_mode"]["bulk_approval"]["by_kind"]["free_text"]["total"], 1)
        self.assertEqual(out["by_path"]["city"]["evidence"]["total"], 2)
        self.assertEqual(out["by_issue_tag"]["privacy_instruction"]["evidence"]["total"], 1)
        self.assertEqual(out["priority"]["evidence"]["total"], 1)
        self.assertEqual(out["disputed"]["evidence"]["total"], 1)
        self.assertEqual(encoded(out), encoded(aggregate(list(reversed(rows)), "fixture", {})))

    def test_archived_decisions_reproduce_summary_with_no_workbook_or_full_text(self):
        data, checksum = read_json(RESULTS / DECISIONS)
        self.assertEqual(len(data["decisions"]), 250)
        provenance, protected, archive = local_context()
        rebuilt = summarize(data, checksum, provenance, protected, archive)
        exported = (RESULTS / SUMMARY).read_bytes()
        self.assertEqual(sha256(encoded(rebuilt)).digest(), sha256(exported).digest())
        self.assertEqual(rebuilt["by_approval_mode"]["individual_confirmation"]["total"], 102)
        self.assertEqual(rebuilt["by_approval_mode"]["bulk_approval"]["total"], 148)
        self.assertEqual([sum(item["total"] for item in rebuilt[key].values()) for key in ("priority", "disputed")],
                         [87, 14])
        for row in data["decisions"]:
            self.assertTrue({"prepared_text", "actual_value", "expected_value", "reference_quotes", "actual_evidence"}
                            .isdisjoint(row))
        for output in (encoded(data), exported):
            self.assertTrue(all(span not in output.decode().casefold() for span in protected))
