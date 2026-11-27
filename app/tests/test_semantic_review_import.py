"""Exercise the XLSX import with small, synthetic Open XML fixtures."""

import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from import_semantic_review import (
    APPROVAL_MODES, DECISIONS, HUMAN, SUMMARY, approval_mode, expected_cells,
    import_approved, publish, resolve_decision, validate_approvals, validate_workbook, verified_input,
)
from semantic_review_xlsx import OFFICE_REL, PACKAGE_REL, SHEET_NS, ReviewError, queue_cells


INDIVIDUAL, BULK = APPROVAL_MODES


def item(index=1, **changes):
    return {
        "review_id": f"mock-development/m1-{index:03}/evidence/service_type", "case_id": f"m1-{index:03}",
        "dataset": "mock-development", "split": "development", "provider": "mock", "category": "typical_towing",
        "kind": "evidence", "path": "service_type", "source_index": index,
        "expected_value": "towing", "actual_value": "towing", "ai_recommendation": "sufficient",
        "ai_rationale": "Клиент просит эвакуатор.", "issue_tag": "none", "needs_attention": False, "disputed": False,
        "prepared_text": "Пришлите эвакуатор.", "expected_reference_present": True,
        "reference_quotes": ["Пришлите эвакуатор"], "actual_evidence": "Пришлите эвакуатор", **changes,
    }


def human_row(source, decision="confirmed", comment=INDIVIDUAL, status="reviewed"):
    return {**expected_cells(source), **dict(zip(HUMAN, (decision, comment, status)))}


def workbook(rows, *, formula=None):
    data = io.BytesIO()
    headers = list(reversed(rows[0]))
    sheet = ET.Element(f"{SHEET_NS}worksheet")
    sheet_data = ET.SubElement(sheet, f"{SHEET_NS}sheetData")
    for number, values in enumerate([dict(zip(headers, headers)), *rows], 1):
        row = ET.SubElement(sheet_data, f"{SHEET_NS}row", r=str(number))
        for col, label in enumerate(headers):
            value = values.get(label)
            if value is None:
                continue
            letter = chr(ord("A") + col)
            cell = ET.SubElement(row, f"{SHEET_NS}c", r=f"{letter}{number}")
            if number == 2 and label == formula:
                ET.SubElement(cell, f"{SHEET_NS}f").text = '="sensitive synthetic placeholder"'
            if type(value) is int:
                ET.SubElement(cell, f"{SHEET_NS}v").text = str(value)
            else:
                cell.set("t", "inlineStr")
                inline = ET.SubElement(cell, f"{SHEET_NS}is")
                ET.SubElement(inline, f"{SHEET_NS}t").text = value
    with ZipFile(data, "w") as archive:
        archive.writestr("xl/workbook.xml", f'<workbook xmlns="{SHEET_NS[1:-1]}" xmlns:r="{OFFICE_REL[1:-1]}">'
                         '<sheets><sheet name="Очередь" r:id="r1"/></sheets></workbook>')
        archive.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{PACKAGE_REL[1:-1]}">'
                         f'<Relationship Id="r1" Type="{OFFICE_REL[1:-1]}/worksheet" '
                         'Target="worksheets/sheet42.xml"/></Relationships>')
        archive.writestr("xl/worksheets/sheet42.xml", ET.tostring(sheet, encoding="utf-8"))
    return data.getvalue()


class SemanticReviewImportTest(unittest.TestCase):
    def test_success_checks_by_header_and_keeps_json_representations_distinct(self):
        records = [item(1, prepared_text="", expected_value=[], actual_value=False, actual_evidence=None),
                   item(2, expected_value=None, actual_value="", actual_evidence="")]
        worksheet = [human_row(row) for row in reversed(records)]
        headers = (*expected_cells(records[0]), *HUMAN)
        cells = queue_cells(workbook(worksheet), headers)
        self.assertEqual(cells[0]["Ожидалось · JSON"], "null")
        self.assertEqual(cells[0]["Получено · JSON"], '""')
        self.assertEqual(cells[1]["Ожидалось · JSON"], "[]")
        self.assertEqual(cells[1]["Получено · JSON"], "false")
        self.assertEqual(cells[1]["Подготовленный текст"], '""')
        result = validate_workbook(records, cells, 2)
        self.assertEqual([r["review_id"] for r in result], [r["review_id"] for r in records])
        self.assertTrue(all(row["semantic_category"] == "sufficient" for row in result))

    def test_rejects_missing_duplicated_and_unknown_ids_and_wrong_count(self):
        original = item()
        source = [original, item(2)]
        first, second = map(human_row, source)
        cases = (
            ([first, {**second, "review_id": None}], "missing_review_id"),
            ([first, first], "duplicate_review_id"),
            ([first, human_row(item(3))], "unknown_review_id"),
            ([first], "wrong_review_count"),
        )
        for rows, code in cases:
            with self.subTest(code=code), self.assertRaisesRegex(ReviewError, code):
                validate_workbook(source, rows, 2)

    def test_rejects_edited_immutable_cells_and_invalid_human_cells(self):
        original = item()
        row = human_row(original)
        changes = (
            ("Оценка ИИ", "insufficient", "ai_recommendation_mismatch"),
            ("Подготовленный текст", "Другое сообщение", "immutable_review_cell_changed"),
            ("Провайдер", "oracle", "immutable_review_cell_changed"),
            ("Получено · JSON", '""', "immutable_review_cell_changed"),
            (HUMAN[0], "meaning_preserved", "invalid_human_decision"),
            (HUMAN[0], None, "invalid_human_decision"),
            (HUMAN[1], "", "missing_human_comment"),
            (HUMAN[2], "pending", "review_not_completed"),
            (HUMAN[1], "Согласна.", "unrecognized_approval_comment"),
        )
        for name, value, code in changes:
            with self.subTest(field=name), self.assertRaisesRegex(ReviewError, code):
                validate_workbook([original], [{**row, name: value}], 1)

    def test_formula_in_decision_comment_status_or_id_is_rejected_without_value(self):
        example = human_row(item())
        for field in (*HUMAN, "review_id"):
            with self.subTest(field=field), self.assertRaisesRegex(ReviewError, "^formula_in_review_queue$"):
                queue_cells(workbook([example], formula=field), example.keys())

    def test_explicit_alternative_is_interpretable_but_not_part_of_this_frozen_release(self):
        self.assertEqual(resolve_decision("evidence", "sufficient", "insufficient"), "insufficient")
        original = item()
        result = validate_workbook([original], [human_row(original, decision="insufficient")], 1)
        with self.assertRaisesRegex(ReviewError, "unexpected_human_override"):
            validate_approvals(result)

    def test_approval_provenance_checks_priority_disputed_and_counts(self):
        for flag in ("needs_attention", "disputed"):
            with self.subTest(flag=flag), self.assertRaisesRegex(ReviewError, "priority_or_disputed_bulk_approval"):
                original = item(**{flag: True})
                validate_approvals(validate_workbook([original], [human_row(original, comment=BULK)], 1))
        original = item()
        result = validate_workbook([original], [human_row(original, comment=BULK)], 1)
        with self.assertRaisesRegex(ReviewError, "approval_distribution_mismatch"):
            validate_approvals(result)

    def test_unrecognized_comment_is_never_exported_or_included_in_diagnostic(self):
        marker = "removed-synthetic-fixture"
        with self.assertRaises(ReviewError) as error:
            approval_mode(marker)
        self.assertEqual(str(error.exception), "unrecognized_approval_comment")
        self.assertNotIn(marker, str(error.exception))

    def test_bad_source_or_incomplete_input_creates_no_output(self):
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "output"
            with self.assertRaisesRegex(ReviewError, "missing_or_linked_source_manifest"):
                import_approved(Path(temp), destination)
            self.assertFalse(destination.exists())
            manifest = Path(temp) / "SHA256SUMS"
            manifest.write_text(f'{"0" * 64}  semantic-review.json\n', encoding="utf-8")
            with self.assertRaisesRegex(ReviewError, "source_checksum_manifest_mismatch"):
                verified_input(Path(temp))
            with (patch("import_semantic_review.verified_input", return_value=({"rows": []}, b"")),
                  patch("import_semantic_review.local_context", return_value=({}, (), {})),
                  self.assertRaisesRegex(ReviewError, "wrong_review_count")):
                import_approved(Path(temp), destination)
            self.assertFalse(destination.exists())

    def test_publish_rolls_back_its_partial_output_and_preserves_an_existing_file(self):
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp)
            existing = destination / SUMMARY
            existing.write_bytes(b"existing")
            with self.assertRaisesRegex(ReviewError, "output_publish_failed_or_already_exists"):
                publish(destination, {DECISIONS: b"new", SUMMARY: b"new"})
            self.assertFalse((destination / DECISIONS).exists())
            self.assertEqual(existing.read_bytes(), b"existing")

    def test_module_and_local_context_do_not_open_dotenv_or_use_network(self):
        script = """
import os, sys
def audit(event, args):
    if event == 'open' and isinstance(args[0], (str, bytes)) and os.path.basename(os.fsdecode(args[0])) == '.env':
        raise SystemExit(23)
    if event.startswith('socket.'):
        raise SystemExit(24)
sys.addaudithook(audit)
import import_semantic_review
assert len(import_semantic_review.local_context()[2]) == 250
"""
        app = Path(__file__).resolve().parents[1]
        result = subprocess.run([sys.executable, "-B", "-c", script], cwd=app, env={}, capture_output=True)
        self.assertEqual(result.returncode, 0)
