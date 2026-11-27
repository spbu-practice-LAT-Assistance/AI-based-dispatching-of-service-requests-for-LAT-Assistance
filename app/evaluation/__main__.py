"""Explicit CLI for local experiments and future controlled GigaChat runs."""

import argparse
import asyncio
import re
import subprocess
from pathlib import Path

from evaluation.admission import ExternalError, SPLITS, approve_plan, approved_corpus, load_admission, preflight
from evaluation.dataset import CORPUS_SHA256, DEFAULT_DATASET, load_dataset
from evaluation.external import EVIDENCE_DIAGNOSTIC_CASES, combine_development, execute_external
from evaluation.reporting import manifest, write_json, write_reports
from evaluation.runner import experiment_scope, run


class SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "invalid_arguments\n")


def parse_args():
    parser = SafeArgumentParser(description="Оценка модуля 1.", exit_on_error=False)
    parser.add_argument("--mode", required=True, choices=("oracle", "provider", "privacy", "preflight", "combine"))
    parser.add_argument("--provider", choices=("mock", "gigachat"), default="mock")
    parser.add_argument("--split", choices=(*SPLITS, "all"), default="all")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--sha256", default=CORPUS_SHA256)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--allow-external", action="store_true")
    parser.add_argument("--admission-manifest", type=Path)
    parser.add_argument("--confirm-admission", metavar="SHA256")
    parser.add_argument("--max-calls", type=int)
    parser.add_argument("--case-ids", metavar="ID,ID")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--diagnose-evidence", action="store_true")
    parser.add_argument("--from-run", type=Path, action="append", default=[])
    try:
        args = parser.parse_args()
    except argparse.ArgumentError:
        parser.error("invalid_arguments")
    return parser, args


def validate_options(args):
    external = args.provider == "gigachat"
    if args.diagnose_evidence and (
        not external or args.mode != "provider" or args.split != "development" or args.resume
        or not args.case_ids or not set(args.case_ids.split(",")) <= EVIDENCE_DIAGNOSTIC_CASES
        or args.max_calls not in range(1, len(EVIDENCE_DIAGNOSTIC_CASES) + 1)
    ):
        raise ExternalError("invalid_evidence_diagnostic_scope")
    if external:
        if args.mode != "provider" or args.split not in SPLITS:
            raise ExternalError("invalid_external_scope")
        if not args.allow_external:
            raise ExternalError("external_permission_required")
        if args.admission_manifest is None:
            raise ExternalError("admission_manifest_required")
        if args.max_calls is None or args.max_calls <= 0:
            raise ExternalError("invalid_max_calls")
        if not args.confirm_admission or not re.fullmatch(r"[a-f0-9]{64}", args.confirm_admission):
            raise ExternalError("admission_not_confirmed")
    elif (args.allow_external or args.resume or args.confirm_admission is not None
          or args.max_calls is not None or args.case_ids is not None):
        raise ExternalError("invalid_arguments")
    if args.mode == "preflight" and args.split not in SPLITS:
        raise ExternalError("invalid_preflight_scope")
    if args.mode == "combine":
        if args.split != "development" or not args.from_run or args.admission_manifest is None:
            raise ExternalError("invalid_combine_scope")
    elif args.from_run or (args.admission_manifest is not None and not external):
        raise ExternalError("invalid_arguments")
    if args.output_dir.exists() and not args.resume:
        raise ExternalError("output_directory_exists")
    if not re.fullmatch(r"[0-9a-f]{64}", args.sha256):
        raise ExternalError("invalid_corpus_sha256")


def dispatch(args):
    validate_options(args)
    if args.provider == "gigachat" or args.mode in {"preflight", "combine"}:
        dataset, digest = approved_corpus(args.dataset, args.sha256)
    else:
        corpus = args.dataset.resolve()
        if corpus.suffix != ".json":
            raise ExternalError("invalid_corpus_path")
        dataset, digest = load_dataset(corpus, args.sha256)

    if args.mode == "preflight":
        record, _ = preflight(dataset, digest, args.split)
        args.output_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
        write_json(args.output_dir / "admission.json", record)
        print(f"Офлайн-проверка завершена. К ревью допущено случаев: {len(record['admitted'])}.")
        return 0
    if args.mode == "combine":
        record, digest_manifest, _ = load_admission(dataset, digest, args.split, args.admission_manifest)
        combine_development(args.from_run, args.output_dir, record["admitted"], digest_manifest,
                            record["method_sha256"], digest)
        print("Отчёт Development сформирован локально.")
        return 0
    if args.provider == "gigachat":
        requested = args.case_ids.split(",") if args.case_ids is not None else None
        plan, selected, included = approve_plan(
            args.split, args.admission_manifest, args.confirm_admission, requested, args.max_calls,
        )
        metadata = manifest(dataset, digest, selected, included, args)
        report = asyncio.run(execute_external(
            plan, included, metadata, args.output_dir, resume=args.resume, allow_external=args.allow_external,
            diagnose_evidence=args.diagnose_evidence,
        ))
        print(f"Завершено случаев: {report['execution']['completed']}/{report['execution']['planned']}.")
        reason = report["metadata"]["stop_reason"]
        if reason:
            print(reason)
        return 130 if reason == "interrupted" else int(bool(reason))

    selected, included = experiment_scope(dataset.cases, args.mode, args.split)
    if not included:
        raise ExternalError("empty_experiment_scope")
    metadata = manifest(dataset, digest, selected, included, args)
    results, review = asyncio.run(run(included, mode=args.mode, provider=args.provider))
    write_reports(args.output_dir, metadata, results, review)
    print(f"Отчёт записан. Обработано строк области эксперимента: {len(included)}.")
    return 0


def main():
    parser, args = parse_args()
    try:
        return dispatch(args)
    except ExternalError as exc:
        parser.exit(2, f"{exc.args[0]}\n")
    except KeyboardInterrupt:
        parser.exit(130, "interrupted\n")
    except (OSError, subprocess.CalledProcessError):
        parser.exit(2, "local_io_error\n")
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        code = "corpus_sha256_mismatch" if exc.args == ("corpus_sha256_mismatch",) else "invalid_local_input"
        parser.exit(2, f"{code}\n")


if __name__ == "__main__":
    raise SystemExit(main())
