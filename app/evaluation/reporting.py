"""Capture run provenance and write local machine-readable and Markdown reports."""

import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from evaluation.dataset import DEFAULT_DATASET, ROOT
from evaluation.metrics import OBJECTIVE_PATHS


REPORT_VERSION = 1
METHOD_VERSION = "ms1.7.1-v1"
IMPLEMENTATION_VERSION = "ms1.7.3a"


def git(*args):
    return subprocess.check_output(("git", *args), cwd=ROOT, text=True).rstrip("\n")


def method_sha256():
    method = (ROOT / "docs/module1/evaluation.md").read_text(encoding="utf-8")
    method = method.split("## Методика будущего бенчмарка", 1)[1].split("\n## ", 1)[0]
    return hashlib.sha256(method.encode("utf-8")).hexdigest()


def manifest(dataset, digest, selected, included, args):
    root_sources = ("app/nlp_config.py", "app/pixi.lock", "app/pixi.toml", "app/tests/test_evaluation_benchmark.py")
    sources = {ROOT / name for name in root_sources}
    for package in ("evaluation", "schemas", "services", "models"):
        sources.update((ROOT / "app" / package).glob("*.py"))
    included_ids = {item.case.case_id for item in included}
    return {
        "report_version": REPORT_VERSION,
        "implementation_version": IMPLEMENTATION_VERSION,
        "method_version": METHOD_VERSION,
        "method_sha256": method_sha256(),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "corpus_version": dataset.schema_version,
        "corpus_sha256": digest,
        "git_head": git("rev-parse", "HEAD"),
        "git_branch": git("branch", "--show-current"),
        "git_status": git("status", "--short", "--untracked-files=all").splitlines(),
        "python_version": sys.version.split()[0],
        "source_sha256": {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                          for path in sorted(sources)},
        "run_parameters": {
            "mode": args.mode, "split": args.split,
            "provider": args.provider if args.mode != "oracle" else None,
            "dataset": str(DEFAULT_DATASET.relative_to(ROOT)) if args.dataset.resolve() == DEFAULT_DATASET else "custom",
            "expected_corpus_sha256": args.sha256,
            "retries": 0, "concurrency": 1,
        },
        "provider_model": None,
        "provider_implementation": "services.mock_nlp.MockNLPAdapter" if args.provider == "mock" and args.mode != "oracle" else None,
        "provider_implementation_sha256": (
            hashlib.sha256((ROOT / "app/services/mock_nlp.py").read_bytes()).hexdigest()
            if args.provider == "mock" and args.mode != "oracle" else None
        ),
        "prompt": None,
        "rules": {
            "preparation": "minimize_nlp_text, usable unmasked text, residual pattern check",
            "comparison": "strict codes and types, own-side city/brand/model normalization, equipment code sets",
            "objective_paths": sorted(OBJECTIVE_PATHS),
            "privacy": "offline_only excluded from common cohort",
            "p95": "nearest_rank",
        },
        "scope": {
            "selected_case_ids": [item.case.case_id for item in selected],
            "included_case_ids": [item.case.case_id for item in included],
            "potentially_allowed_case_ids": [item.case.case_id for item in selected if item.cohort == "text"],
            "admitted_case_ids": [item.case.case_id for item in selected if item.cohort == "text" and not item.exclusion],
            "structured_case_ids": [item.case.case_id for item in selected if item.cohort == "structured"],
            "offline_only_case_ids": [item.case.case_id for item in selected if item.cohort == "offline_only"],
            "common_cohort_exclusions": {item.case.case_id: item.exclusion for item in selected if item.exclusion},
            "experiment_exclusions": {
                item.case.case_id: (
                    (item.exclusion or "not_selected") if args.mode == "provider" else "outside_privacy_cohort"
                )
                for item in selected if item.case.case_id not in included_ids
                or (args.mode == "provider" and item.cohort == "text" and item.exclusion)
            },
            "unscored_nlp_paths": {item.case.case_id: item.case.unscored_nlp_paths
                                   for item in included if item.case.unscored_nlp_paths},
        },
    }


def write_json(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write("\n")


def decimal(value):
    return "—" if value is None else f"{value:.4f}"


def fraction(value):
    return f"{value['numerator']}/{value['denominator']} ({decimal(value['value'])})"


def markdown(report):
    lines = [
        "# Оценка модуля 1",
        "",
        f"Режим `{report['metadata']['run_parameters']['mode']}`.",
        "",
        "| Раздел | Группа | Случаи | Вызовы NLP | Решения готовности верны | False Ready Rate | Без решения |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    if "execution" in report:
        execution = report["execution"]
        lines[4:4] = [
            f"Статус `{report['metadata']['completeness']}`. "
            f"Завершено {execution['completed']} из {execution['planned']}, "
            f"с неопределённым исходом {execution['uncertain']}, не начато {execution['not_executed']}.",
            "",
        ]
    for split, groups in report["by_split"].items():
        for cohort, group in groups.items():
            pipeline = group["pipeline"]
            lines.append(
                f"| {split} | {cohort} | {group['case_count']} | {group['nlp_calls']} | "
                f"{fraction(pipeline['accuracy'])} | {fraction(pipeline['false_ready_rate'])} | "
                f"{pipeline['no_decision']} |"
            )
    for split, groups in report["by_split"].items():
        for cohort, group in groups.items():
            if (data := group["extraction"]) is None:
                continue
            lines.extend([
                "",
                f"## {split} · {cohort}",
                "",
                f"TP {data['tp']}, FP {data['fp']}, FN {data['fn']}, TN {data['tn']}.",
                "",
                f"Precision {fraction(data['precision'])}, Recall {fraction(data['recall'])}, "
                f"F1 {decimal(data['f1'])}, Exact Match {fraction(data['exact_match'])}.",
                "",
                f"Сквозная полнота {fraction(data['end_to_end_recall'])}. "
                f"Формально валидные цитаты {fraction(group['evidence_formal'])}.",
            ])
    lines.extend([
        "", f"Записи с расхождениями или сбоями — {len(report['differences'])}.",
        f"Материалы для ручного ревью — {sum(report['manual_review_pending'].values())}.",
    ])
    if findings := sum(len(row.get("privacy_findings", ())) for row in report["cases"]):
        lines.append(f"Срабатывания проверки конфиденциальности ответа — {findings}.")
    lines.extend([
        "", "Подробные счётчики, матрицы и задержки приведены в [результатах JSON](report.json). "
        "Свободный текст и смысл цитат вынесены в [очередь ручного ревью](manual-review.json).", "",
    ])
    return "\n".join(lines)


def write_reports(output_dir: Path, metadata, results, review):
    output_dir.mkdir(parents=True, exist_ok=False)
    report = {"metadata": metadata, **results}
    write_json(output_dir / "report.json", report)
    write_json(output_dir / "manual-review.json", review)
    with (output_dir / "report.md").open("x", encoding="utf-8") as stream:
        stream.write(markdown(report))
