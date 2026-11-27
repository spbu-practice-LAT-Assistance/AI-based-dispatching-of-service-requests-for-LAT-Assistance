"""Import MS1.7.4b approvals and rebuild the semantic summary entirely offline."""

import argparse
from collections import Counter, defaultdict
from pathlib import Path
import json
import os
import re
from tempfile import TemporaryDirectory

from build_evaluation_comparison import REPORT_FILES, check_safe
from evaluation.admission import read_json, sha256
from evaluation.dataset import DEFAULT_DATASET, ROOT, load_dataset
from evaluation.metrics import rate
from evaluation.reporting import METHOD_VERSION, method_sha256
from semantic_review_xlsx import ReviewError, queue_cells, require


RESULTS = ROOT / "docs/module1/evaluation-results"
DECISIONS = "semantic-review-decisions.json"
SUMMARY = "semantic-summary.json"
FORMAT_VERSION = 1
APPROVAL_METHOD = "ai_assisted_semantic_review_with_human_approval"
SOURCE_HASHES = {
    "semantic-review.json": "f9777e6a43cf2389533cc451b39ea6ecc1c3c1e223a2947932d5a8fdd142105d",
    "semantic-review.xlsx": "8734284841cb9ab22a80a44dbb86c028dc2a4c9d0da4e665c1660392895ce514",
    "review-guide.md": "0419cf465ac3bced27f2dcf95127c68b094e64783737495b4a8fa2564e66b106",
    "disputed.md": "f8b36821ef814773d2e1aa55bd597dc0a801a95efd5bac439bf035b7dabaf1bd",
}
APPROVAL_MODES = {
    "Согласна с приведённым обоснованием.": "individual_confirmation",
    "Пакетно одобрено пользователем; без индивидуального человеческого ревью этой строки.": "bulk_approval",
}
EXPECTED_APPROVALS = {
    "mock-development": (23, 15), "mock-evaluation": (36, 59), "oracle": (0, 11),
    "privacy": (4, 7), "gigachat-development": (23, 28), "gigachat-evaluation": (16, 28),
}
EVIDENCE = ("sufficient", "partial_support", "insufficient", "contradicted", "human_decision")
FREE_TEXT = ("meaning_preserved", "partial_meaning", "distorted", "omitted", "unsupported_addition")
CATEGORIES = {"evidence": EVIDENCE, "free_text": FREE_TEXT, "card_free_text": FREE_TEXT}
EXPECTED_CATEGORIES = {
    "evidence": (154, 0, 16, 2, 0), "free_text": (6, 5, 0, 38, 6), "card_free_text": (12, 0, 0, 11, 0),
}
IDENTITY = ("dataset", "case_id", "kind", "path")
ARCHIVE_FIELDS = ("case_id", "split", "provider", "kind", "path", "expected_value", "actual_value",
                  "reference_quotes", "actual_evidence")
DECISION_FIELDS = ("review_id", *IDENTITY, "split", "provider", "category", "source_index",
                   "ai_recommendation", "needs_attention", "disputed", "issue_tag")
ISSUE_TAGS = frozenset({"none", "detail", "omission", "wrong_field", "vehicle", "noncanonical", "service",
                        "readiness", "negation", "privacy_instruction"})
HUMAN = ("Решение человека", "Комментарий человека", "Статус человека")
SHA_PATTERN = r"[a-f0-9]{64}"


def json_value(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def expected_cells(row):
    yes_no = {True: "Да", False: "Нет"}
    card = row.get("card_context")
    return {
        "Обращение": row["case_id"], "Набор": row["dataset"], "Вид": row["kind"], "Поле": row["path"],
        "Оценка ИИ": row["ai_recommendation"], "Приоритет": yes_no[row["needs_attention"]],
        "Обоснование ИИ": row["ai_rationale"], "Подготовленный текст": row["prepared_text"] or '""',
        "Ожидалось · JSON": json_value(row["expected_value"]), "Получено · JSON": json_value(row["actual_value"]),
        "Фактическая цитата": (
            row["actual_evidence"] if row["actual_evidence"] else json_value(row["actual_evidence"])
        ),
        "Эталонные цитаты": "\n".join(row["reference_quotes"]) or "[]",
        "Контекст карточки": "\n".join(f"{key}\n{json_value(value)}" for key, value in card.items()) if card else "—",
        "Замечание": row["issue_tag"], "Спорно": yes_no[row["disputed"]], "Часть": row["split"],
        "Провайдер": row["provider"], "Категория": row["category"], "review_id": row["review_id"],
        "Эталон задан": yes_no[row["expected_reference_present"]], "№ в источнике": row["source_index"],
    }


def validate_identity(rows):
    by_id = {}
    for row in rows:
        review_id = row.get("review_id")
        require(isinstance(review_id, str) and review_id, "missing_review_id")
        require(review_id not in by_id, "duplicate_review_id")
        by_id[review_id] = row
    return by_id


def resolve_decision(kind, recommendation, decision):
    require(kind in CATEGORIES and recommendation in CATEGORIES[kind], "invalid_ai_recommendation")
    if decision == "confirmed":
        return recommendation
    require(decision in CATEGORIES[kind], "invalid_human_decision")
    return decision


def approval_mode(comment):
    require(isinstance(comment, str) and comment.strip(), "missing_human_comment")
    require(comment in APPROVAL_MODES, "unrecognized_approval_comment")
    return APPROVAL_MODES[comment]


def validate_workbook(source, worksheet, expected_total):
    by_id = validate_identity(source)
    excel = validate_identity(worksheet)
    require(not excel.keys() - by_id.keys(), "unknown_review_id")
    require(len(source) == expected_total and len(worksheet) == expected_total, "wrong_review_count")
    require(excel.keys() == by_id.keys(), "missing_review_id")
    decisions = []
    for review_id in sorted(by_id):
        row = by_id[review_id]
        cells = excel[review_id]
        for column, expected in expected_cells(row).items():
            if column == "Оценка ИИ":
                require(cells.get(column) == expected, "ai_recommendation_mismatch")
            else:
                require(cells.get(column) == expected, "immutable_review_cell_changed")
        decision, comment, status = (cells.get(header) for header in HUMAN)
        require(status == "reviewed", "review_not_completed")
        result = resolve_decision(row["kind"], row["ai_recommendation"], decision)
        decisions.append({
            **{key: row[key] for key in DECISION_FIELDS},
            "human_decision": decision, "semantic_category": result,
            "human_comment": comment, "approval_mode": approval_mode(comment), "human_status": status,
        })
    return decisions


def validate_approvals(rows, expected=EXPECTED_APPROVALS, priorities=87, disputed=14):
    validate_identity(rows)
    counts = defaultdict(Counter)
    extra_individual = Counter()
    for row in rows:
        require(row["human_status"] == "reviewed", "review_not_completed")
        resolved = resolve_decision(row["kind"], row["ai_recommendation"], row["human_decision"])
        require(row["human_decision"] == "confirmed" and row["semantic_category"] == resolved,
                "unexpected_human_override")
        mode = approval_mode(row["human_comment"])
        require(row["approval_mode"] == mode, "approval_mode_mismatch")
        counts[row["dataset"]][mode] += 1
        if row["needs_attention"] or row["disputed"]:
            require(mode == "individual_confirmation", "priority_or_disputed_bulk_approval")
        elif mode == "individual_confirmation":
            extra_individual[row["dataset"]] += 1
    actual = {key: tuple(counts[key][mode] for mode in APPROVAL_MODES.values()) for key in expected}
    require(set(counts) == set(expected) and actual == expected, "approval_distribution_mismatch")
    require(sum(row["needs_attention"] for row in rows) == priorities
            and sum(row["disputed"] for row in rows) == disputed, "priority_distribution_mismatch")
    require(extra_individual == Counter({"mock-development": 15}), "additional_confirmation_mismatch")


def local_context():
    dataset, corpus_hash = load_dataset(DEFAULT_DATASET)
    comparison, comparison_hash = read_json(RESULTS / "comparison.json")
    method_hash = method_sha256()
    require(comparison["corpus_sha256"] == corpus_hash and comparison["method_version"] == METHOD_VERSION
            and comparison["method_sha256"] == method_hash, "comparison_identity_mismatch")
    provenance = {"method_version": METHOD_VERSION, "method_sha256": method_hash, "corpus_sha256": corpus_hash,
                  "objective_comparison_sha256": comparison_hash}
    protected = tuple(span.casefold() for case in dataset.cases if case.privacy for span in case.privacy.protected_spans)
    cases = {case.case_id: case.category for case in dataset.cases}
    archive = {}
    for name in EXPECTED_APPROVALS:
        rows, _ = read_json(RESULTS / name / "manual-review.json")
        for index, original in enumerate(rows, 1):
            require(original["status"] == "pending" and original["reviewer_comment"] is None,
                    "original_queue_status_changed")
            review_id = "/".join((name, original["case_id"], original["kind"], original["path"]))
            require(review_id not in archive, "duplicate_archive_review_id")
            archive[review_id] = {
                **original, "dataset": name, "source_index": index, "category": cases[original["case_id"]],
            }
    return provenance, protected, archive


def validate_archive(rows, archive, content=False):
    index = validate_identity(rows)
    require(index.keys() == archive.keys(), "archive_review_id_mismatch")
    fields = ARCHIVE_FIELDS if content else ("case_id", "split", "provider", "kind", "path")
    for review_id, row in index.items():
        original = archive[review_id]
        require(all(json_value(row[key]) == json_value(original[key])
                    for key in (*fields, "dataset", "source_index", "category")), "archive_review_value_mismatch")
        require(row["issue_tag"] in ISSUE_TAGS
                and type(row["needs_attention"]) is bool and type(row["disputed"]) is bool,
                "invalid_review_attributes")


def grouped(rows, field, keys=None):
    groups = defaultdict(list)
    for row in rows:
        groups[row[field]].append(row)
    return (
        (key, groups[key]) for key in (sorted(groups) if keys is None else keys)
    )


def kind_counts(rows):
    result = {}
    for kind, group in grouped(rows, "kind", CATEGORIES):
        counts = Counter(row["semantic_category"] for row in group)
        result[kind] = {
            "total": len(group),
            "categories": {code: rate(counts[code], len(group)) for code in CATEGORIES[kind]},
        }
    return result


def aggregate(rows, decisions_sha256, provenance):
    """Keep denominators local to each review kind and subgroup."""
    return {
        "schema_version": FORMAT_VERSION,
        "decisions_sha256": decisions_sha256,
        **provenance,
        "approval_method": APPROVAL_METHOD,
        "total": len(rows),
        "by_kind": kind_counts(rows),
        "by_dataset": {
            key: {
                "total": len(group), "by_kind": kind_counts(group),
                "by_approval_mode": {mode: len(subset) for mode, subset in grouped(
                    group, "approval_mode", APPROVAL_MODES.values())},
                "priority": sum(row["needs_attention"] for row in group),
                "disputed": sum(row["disputed"] for row in group),
            }
            for key, group in grouped(rows, "dataset", EXPECTED_APPROVALS)
        },
        "by_approval_mode": {
            key: {"total": len(group), "by_kind": kind_counts(group)}
            for key, group in grouped(rows, "approval_mode", APPROVAL_MODES.values())
        },
        "by_path": {key: kind_counts(group) for key, group in grouped(rows, "path")},
        "by_issue_tag": {key: kind_counts(group) for key, group in grouped(rows, "issue_tag", sorted(ISSUE_TAGS))},
        "priority": kind_counts([row for row in rows if row["needs_attention"]]),
        "disputed": kind_counts([row for row in rows if row["disputed"]]),
    }


def verified_input(directory):
    manifest_path = directory / "SHA256SUMS"
    require(manifest_path.is_file() and not manifest_path.is_symlink(), "missing_or_linked_source_manifest")
    manifest = {}
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        digest, delimiter, filename = line.partition("  ")
        require(delimiter and re.fullmatch(SHA_PATTERN, digest)
                and filename in (*SOURCE_HASHES, "git-status.txt") and filename not in manifest,
                "invalid_source_checksum_manifest")
        manifest[filename] = digest
    require(all(manifest.get(filename) == digest for filename, digest in SOURCE_HASHES.items()),
            "source_checksum_manifest_mismatch")
    for filename, digest in manifest.items():
        path = directory / filename
        require(path.is_file() and not path.is_symlink(), "missing_or_linked_source_file")
        require(sha256(path.read_bytes()) == digest, f"source_checksum_mismatch:{filename}")
    source, source_hash = read_json(directory / "semantic-review.json")
    require(source_hash == SOURCE_HASHES["semantic-review.json"] and source["format_version"] == FORMAT_VERSION,
            "invalid_source_queue")
    for path in [DEFAULT_DATASET, RESULTS / "comparison.json",
                 *(RESULTS / name / file for name in EXPECTED_APPROVALS for file in REPORT_FILES)]:
        require(not path.is_symlink()
                and source["source_sha256"].get(str(path.relative_to(ROOT))) == sha256(path.read_bytes()),
                "source_archive_checksum_mismatch")
    workbook = directory / "semantic-review-human-250.xlsx"
    require(workbook.is_file() and not workbook.is_symlink(), "missing_or_linked_approved_workbook")
    require(workbook.stat().st_size <= 8 * 1024 * 1024, "oversized_xlsx")
    return source, workbook.read_bytes()


def summarize(value, digest, provenance, protected, archive):
    require(value["schema_version"] == FORMAT_VERSION and value["approval_method"] == APPROVAL_METHOD
            and all(value.get(key) == data for key, data in provenance.items())
            and value.get("source_queue_sha256") == SOURCE_HASHES["semantic-review.json"]
            and isinstance(value.get("approved_workbook_sha256"), str)
            and re.fullmatch(SHA_PATTERN, value["approved_workbook_sha256"]),
            "decisions_provenance_mismatch")
    require(set(value) == {"schema_version", "approval_method", "source_queue_sha256",
                           "approved_workbook_sha256", "decisions", *provenance}, "invalid_decisions_fields")
    rows = value["decisions"]
    require(all(set(row) == {*DECISION_FIELDS, "human_decision", "semantic_category", "human_comment",
                             "approval_mode", "human_status"} for row in rows), "invalid_decision_fields")
    validate_archive(rows, archive)
    validate_approvals(rows)
    result = aggregate(rows, digest, provenance)
    for kind, expected in EXPECTED_CATEGORIES.items():
        require(tuple(value["numerator"] for value in result["by_kind"][kind]["categories"].values()) == expected,
                "semantic_category_distribution_mismatch")
    check_safe(value, protected)
    check_safe(result, protected)
    return result


def publish(directory, artifacts):
    """Stage all files before publishing. Refuse to overwrite existing artifacts."""
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as temp:
        stage = Path(temp)
        for filename, data in artifacts.items():
            (stage / filename).write_bytes(data)
        published = []
        try:
            for filename in artifacts:
                destination = directory / filename
                os.link(stage / filename, destination)
                published.append(destination)
        except OSError:
            for path in published:
                path.unlink()
            raise ReviewError("output_publish_failed_or_already_exists") from None


def encoded(data):
    return (json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")


def import_approved(directory, destination):
    source, workbook = verified_input(directory)
    provenance, protected, archive = local_context()
    rows = source["rows"]
    require(len(rows) == 250, "wrong_review_count")
    validate_archive(rows, archive, content=True)
    cells = queue_cells(workbook, (*expected_cells(rows[0]), *HUMAN))
    decisions = {
        "schema_version": FORMAT_VERSION, "approval_method": APPROVAL_METHOD,
        "source_queue_sha256": SOURCE_HASHES["semantic-review.json"], "approved_workbook_sha256": sha256(workbook),
        **provenance, "decisions": validate_workbook(rows, cells, 250),
    }
    decision_bytes = encoded(decisions)
    summary = summarize(decisions, sha256(decision_bytes), provenance, protected, archive)
    publish(destination, {DECISIONS: decision_bytes, SUMMARY: encoded(summary)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    importer = subparsers.add_parser("import")
    importer.add_argument("--review-dir", type=Path, required=True)
    summarizer = subparsers.add_parser("summarize")
    summarizer.add_argument("--decisions", type=Path, required=True)
    for subparser in (importer, summarizer):
        subparser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "import":
            import_approved(args.review_dir, args.output_dir)
        else:
            require(args.decisions.suffix == ".json" and not args.decisions.is_symlink(), "invalid_decisions_path")
            data, digest = read_json(args.decisions)
            result = summarize(data, digest, *local_context())
            publish(args.output_dir, {SUMMARY: encoded(result)})
    except ReviewError as error:
        parser.exit(1, f"semantic review: {error}\n")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        parser.exit(1, "semantic review: invalid_or_inaccessible_local_data\n")


if __name__ == "__main__":
    main()
