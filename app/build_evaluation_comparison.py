"""Verify archived MS1.7 results and publish an offline matched-cohort comparison."""

import argparse
from collections import Counter
from pathlib import Path

from evaluation.admission import json_sha256, load_admission, read_json, sha256
from evaluation.checkpoint import IDENTITY_FIELDS, read_checkpoint
from evaluation.dataset import DEFAULT_DATASET, ROOT, load_dataset
from evaluation.metrics import rate
from evaluation.reporting import METHOD_VERSION, markdown, method_sha256, write_json
from evaluation.runner import aggregate, compare_pipeline, experiment_scope, summarize_rows
from services.gigachat_prompt import PROMPT_VERSION, SYSTEM_PROMPT
from services.gigachat_response import response_format
from services.nlp_text import contains_sensitive_nlp_text


REPORT_FILES = ("report.json", "report.md", "manual-review.json")
LOCAL_RUNS = ("mock-development", "mock-evaluation", "oracle", "privacy")
REVIEW_KINDS = ("evidence", "free_text", "card_free_text")
PROHIBITED_KEYS = {
    "authorization", "access_token", "oauth_token", "client_secret", "gigachat_auth_key",
    "raw_response", "raw_text", "prepared_text", "ca_bundle", "certificate", "internal_card",
}
HISTORY_RUNS = (
    "gigachat-development-control", "gigachat-development-control-v2", "gigachat-evidence-m1-001",
    "gigachat-development-control-prompt-v2", "gigachat-development-rest-prompt-v2-backup-13",
    "gigachat-development-rest-prompt-v2", "gigachat-development-prompt-v2",
    "gigachat-evaluation-prompt-v2-backup-11", "gigachat-evaluation-prompt-v2",
    "gigachat-evaluation-prompt-v2-backup-16",
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_artifact(directory, name):
    path = directory / name
    require(not path.is_symlink(), "symbolic link in archive")
    return path.read_bytes()


def check_safe(value, protected_spans):
    if isinstance(value, dict):
        for key, child in value.items():
            require(key.casefold() not in PROHIBITED_KEYS, "prohibited field in archive")
            check_safe(key, protected_spans)
            check_safe(child, protected_spans)
    elif isinstance(value, list):
        for child in value:
            check_safe(child, protected_spans)
    elif isinstance(value, str):
        require(not contains_sensitive_nlp_text(value), "sensitive pattern in archive")
        require(not any(span in value.casefold() for span in protected_spans), "protected fixture in archive")
        require("-----BEGIN " not in value, "PEM material in archive")


def index_rows(rows):
    result = {row["case_id"]: row for row in rows}
    require(len(result) == len(rows), "duplicate case_id")
    return result


def match_rows(rows, case_ids, split):
    index = index_rows(rows)
    require(len(set(case_ids)) == len(case_ids), "duplicate matched case_id")
    require(all(case_id in index for case_id in case_ids), "missing matched case")
    selected = [index[case_id] for case_id in case_ids]
    require(all(row["cohort"] == "text" and row["split"] == split for row in selected), "incorrect matched cohort")
    return selected


def distributions(cases):
    readiness = [compare_pipeline(case, None, None).get("ready", {}).get("expected") for case in cases]
    return {
        "categories": dict(Counter(case.category for case in cases)),
        "expected_readiness": {"ready": readiness.count(True), "not_ready": readiness.count(False),
                               "unscored": readiness.count(None)},
    }


def verify_report(directory, cases, digest, protected):
    files = {name: read_artifact(directory, name) for name in REPORT_FILES}
    report, report_hash = read_json(directory / "report.json")
    review, review_hash = read_json(directory / "manual-review.json")
    for name, file_hash in (("report.json", report_hash), ("manual-review.json", review_hash)):
        require(file_hash == sha256(files[name]), "archive changed during read")
    for payload in (report, review):
        check_safe(payload, protected)
    require(files["report.md"] == markdown(report).encode(), "Markdown inconsistent with JSON")
    for payload in files.values():
        text = payload.decode().casefold()
        require(not any(span in text for span in protected), "protected fixture in archive")
    metadata = report["metadata"]
    require(metadata["corpus_sha256"] == digest and metadata["corpus_version"] == 1, "corpus mismatch")
    require(metadata["method_version"] == METHOD_VERSION and metadata["method_sha256"] == method_sha256(),
            "method mismatch")
    index = index_rows(report["cases"])
    mode, split = (metadata["run_parameters"][key] for key in ("mode", "split"))
    for case_id, row in index.items():
        require(case_id in cases and row["split"] == cases[case_id].split
                and row["category"] == cases[case_id].category and split in {"all", row["split"]},
                "case metadata mismatch")
        readiness = compare_pipeline(cases[case_id], None, None).get("ready", {}).get("expected")
        require(row["pipeline"].get("ready", {}).get("expected") == readiness, "readiness reference mismatch")
    require(all(item["case_id"] in index and item["split"] == index[item["case_id"]]["split"]
                and item["provider"] == (metadata["run_parameters"]["provider"] or "oracle")
                and item["kind"] in REVIEW_KINDS and item["status"] == "pending"
                and item["reviewer_comment"] is None for item in review), "manual review mismatch")
    regenerated, _ = aggregate(report["cases"], review, mode)
    require(all(report[k] == value for k, value in regenerated.items()), "stored aggregate mismatch")
    return report, review, files


def verify_external_config(report, admission_hash, preparation_hash):
    metadata = report["metadata"]
    require(metadata["run_parameters"]["provider"] == "gigachat" and metadata["provider_model"] == "GigaChat-2-Max",
            "model or provider mismatch")
    require(metadata["prompt"] == {"version": PROMPT_VERSION, "sha256": sha256(SYSTEM_PROMPT.encode())},
            "prompt mismatch")
    require(metadata["provider_configuration"]["tls_verification"] is True and metadata["usage"] is None,
            "TLS or usage metadata mismatch")
    require(metadata["admission_manifest_sha256"] == admission_hash
            and metadata["preparation_sha256"] == preparation_hash, "admission fingerprint mismatch")
    require(metadata["transport_schema_sha256"] == json_sha256(response_format())
            and metadata["provider_implementation_sha256"] == sha256((ROOT / "app/services/gigachat.py").read_bytes()),
            "transport or adapter fingerprint mismatch")
    for name, digest in metadata["source_sha256"].items():
        path = (ROOT / name).resolve()
        require(path.is_relative_to(ROOT / "app") and not path.name.startswith(".env"), "invalid source path")
        require(sha256(path.read_bytes()) == digest, "source fingerprint mismatch")


def verify_execution(report, planned, states):
    execution = report["execution"]
    index = index_rows(report["cases"])
    require(list(report["metadata"]["scope"]["included_case_ids"]) == planned
            and list(index) == [case_id for case_id in planned if case_id in index]
            and not index.keys() - set(planned), "ordered case plan mismatch")
    require(set(states) == set(index), "checkpoint case mismatch")
    for row in index.values():
        require(row["input_kind"] == "provider" and row["status"] in {"processed", "error"}, "invalid final row")
    missing = [case_id for case_id in planned if case_id not in states]
    no_decision = sum("ready" in row["pipeline"] and row["pipeline"]["ready"]["actual"] is None
                      for row in index.values())
    expected = {
        "planned": len(planned), "started": len(states), "completed": len(index),
        "not_executed": len(missing), "not_executed_case_ids": missing, "uncertain": 0, "uncertain_case_ids": [],
        "valid_responses": sum(row["extraction_error"] is None for row in index.values()),
        "technical_errors": sum(row["status"] == "error" for row in index.values()),
        "without_decision_on_completed": no_decision,
    }
    require(all(execution[key] == value for key, value in expected.items()), "execution counters mismatch")
    require(report["metadata"]["completeness"] == ("partial" if missing else "complete"), "completeness mismatch")
    return expected


def verify_checkpoint(directory, report, review, planned_cases):
    state = read_checkpoint(directory)
    require(state["case_ids"] == list(planned_cases) and all(
        entry["state"] == "completed" for entry in state["entries"].values()
    ), "checkpoint or plan mismatch")
    require(all(report["metadata"][key] == value for key, value in state["metadata"].items())
            and report["metadata"]["stop_reason"] == state["stop_reason"]
            and report["metadata"]["started_at_utc"] == state["started_at_utc"]
            and report["metadata"]["finished_at_utc"] == state["finished_at_utc"]
            and report["metadata"]["max_calls"] == state["max_calls"], "checkpoint metadata mismatch")
    entries = [state["entries"][cid] for cid in state["case_ids"] if cid in state["entries"]]
    require([entry["row"] for entry in entries] == report["cases"]
            and [item for entry in entries for item in entry["review"]] == review, "checkpoint content mismatch")
    verify_execution(report, list(planned_cases), state["entries"])
    require(report["execution"]["without_decision"] == report["execution"]["without_decision_on_completed"] + sum(
        "ready" in compare_pipeline(planned_cases[cid], None, None) for cid in state["case_ids"] if cid not in state["entries"]
    ), "full-plan readiness counter mismatch")
    return state


def verify_prefix(earlier, later):
    require(earlier["case_ids"] == later["case_ids"] and earlier["identity"] == later["identity"]
            and list(earlier["entries"]) == list(later["entries"])[:len(earlier["entries"])]
            and all(later["entries"][key] == value for key, value in earlier["entries"].items()),
            "completed attempts changed on resume")


def comparison_metrics(rows):
    metrics = summarize_rows(rows, categories=True)
    require(metrics["nlp_calls"] == len(rows), "unexpected missing extraction call")
    valid = len(rows) - sum(metrics["extraction_errors"].values())
    metrics["execution"] = {
        "planned": len(rows), "started": len(rows), "completed": len(rows),
        "valid_responses": valid, "technical_errors": sum(row["status"] == "error" for row in rows),
        "valid_response_rate": rate(valid, len(rows)),
    }
    return metrics


def build(source, destination):
    dataset, digest = load_dataset(DEFAULT_DATASET)
    cases = {case.case_id: case for case in dataset.cases}
    protected = tuple(span.casefold() for case in dataset.cases if case.privacy for span in case.privacy.protected_spans)
    local = {name: verify_report(destination / name, cases, digest, protected) for name in LOCAL_RUNS}
    for name, (report, _, _) in local.items():
        params = report["metadata"]["run_parameters"]
        _, planned = experiment_scope(dataset.cases, params["mode"], params["split"])
        require([row["case_id"] for row in report["cases"]] == [item.case.case_id for item in planned],
                f"local cohort mismatch: {name}")

    external = {name: verify_report(source / name, cases, digest, protected) for name in HISTORY_RUNS}
    records = {}
    states = {}
    for split in ("development", "evaluation"):
        path = ROOT / f"docs/module1/evaluation-preflight/{split}/admission.json"
        records[split] = load_admission(dataset, digest, split, path)[:2]
    history = {}
    for name, (report, review, files) in external.items():
        split = report["metadata"]["run_parameters"]["split"]
        admitted, admission_hash = records[split]
        planned = report["metadata"]["scope"]["included_case_ids"]
        require(set(planned) <= admitted["admitted"].keys()
                and report["metadata"]["scope"]["admitted_case_ids"] == list(admitted["admitted"]),
                "external case outside admission")
        verification = {name: sha256(payload) for name, payload in files.items()}
        if (source / name / "checkpoint.json").is_file():
            states[name] = verify_checkpoint(source / name, report, review, {cid: cases[cid] for cid in planned})
            verification["checkpoint.json"] = sha256(read_artifact(source / name, "checkpoint.json"))
        history[name] = {
            "split": split, "prompt": report["metadata"]["prompt"], "file_sha256": verification,
            "completeness": report["metadata"]["completeness"], "stop_reason": report["metadata"]["stop_reason"],
            "execution": report["execution"],
            "errors": {row["case_id"]: row.get("provider_diagnostic", row["extraction_error"])
                       for row in report["cases"] if row["status"] == "error"},
        }
        if report["metadata"]["prompt"]["version"] == PROMPT_VERSION:
            verify_external_config(report, admission_hash, admitted["preparation_sha256"])
    dev = "gigachat-development"
    ev = "gigachat-evaluation"
    control, rest = dev + "-control-prompt-v2", dev + "-rest-prompt-v2"
    combined, evaluation = dev + "-prompt-v2", ev + "-prompt-v2"
    verify_prefix(states[rest + "-backup-13"], states[rest])
    verify_prefix(states[evaluation + "-backup-11"], states[evaluation])
    require(states[evaluation + "-backup-16"] == states[evaluation], "final backup mismatch")
    require(external[evaluation + "-backup-16"][:2] == external[evaluation][:2], "final report backup mismatch")

    batches = (states[control], states[rest])
    require(batches[0]["identity"] == batches[1]["identity"], "incompatible Development batches")
    entries = {}
    for state in batches:
        require(not entries.keys() & state["entries"].keys()
                and state["entries"].keys() == set(state["case_ids"]), "overlapping or incomplete Development batch")
        entries.update(state["entries"])
    report, review, _ = external[combined]
    dev_ids = list(records["development"][0]["admitted"])
    require(entries.keys() == set(dev_ids) and report["metadata"]["source_batch_case_ids"] == [
        state["case_ids"] for state in batches
    ], "combined Development plan mismatch")
    require(report["cases"] == [entries[cid]["row"] for cid in dev_ids]
            and review == [item for cid in dev_ids for item in entries[cid]["review"]], "combined Development rows mismatch")
    require(all(report["metadata"][key] == batches[0]["metadata"][key] for key in IDENTITY_FIELDS),
            "combined Development metadata mismatch")
    verify_execution(report, dev_ids, entries)
    require(report["execution"]["without_decision"] == report["execution"]["without_decision_on_completed"],
            "combined Development readiness mismatch")
    ev_meta = external[evaluation][0]["metadata"]
    require(all(ev_meta[key] == report["metadata"][key] for key in IDENTITY_FIELDS
                if key != "admission_manifest_sha256"), "Development and Evaluation identities differ")
    require(states[evaluation]["case_ids"] == list(records["evaluation"][0]["admitted"]), "Evaluation plan not complete")

    comparison = {
        "method_version": METHOD_VERSION, "method_sha256": method_sha256(), "corpus_sha256": digest,
        "configuration": {k: ev_meta[k] for k in IDENTITY_FIELDS},
        "history": history, "manual_review_inventory": {},
    }
    for name, split in ((dev, "development"), (ev, "evaluation")):
        report, _, files = external[name + "-prompt-v2"]
        mock = local[f"mock-{split}"][0]
        admitted, _ = records[split]
        full_ids = list(admitted["admitted"])
        completed = list(index_rows(report["cases"]))
        require([row["case_id"] for row in mock["cases"] if row["cohort"] == "text"] == full_ids,
                "Mock and GigaChat admission mismatch")
        comparison[split] = {
            "case_ids": completed,
            "coverage": rate(len(completed), len(full_ids)),
            "giga_original_execution": report["execution"],
            "giga_completeness": report["metadata"]["completeness"],
            "giga_stop_reason": report["metadata"]["stop_reason"],
            "distributions": {
                "matched": distributions([cases[cid] for cid in completed]),
                "full_admitted": distributions([cases[cid] for cid in full_ids]),
                "full_split": distributions([case for case in cases.values() if case.split == split]),
            },
            "metrics": {
                "mock": comparison_metrics(match_rows(mock["cases"], completed, split)),
                "gigachat": comparison_metrics(match_rows(report["cases"], completed, split)),
            },
            "archived_report_sha256": {k: sha256(v) for k, v in files.items()},
        }
        if split == "evaluation":
            comparison["mock_full_evaluation"] = {
                "case_ids": full_ids, "metrics": comparison_metrics(match_rows(mock["cases"], full_ids, split)),
            }
    comparison["oracle"] = local["oracle"][0]["by_split"]
    comparison["privacy"] = {
        "by_split": local["privacy"][0]["by_split"],
        "checks_by_case": {r["case_id"]: r["privacy"] for r in local["privacy"][0]["cases"]},
    }
    for name, (_, review, _) in (local | {dev: external[combined], ev: external[evaluation]}).items():
        comparison["manual_review_inventory"][name] = {
            "pending_by_kind": {kind: sum(item["kind"] == kind for item in review) for kind in REVIEW_KINDS},
            "total": len(review),
        }

    # Verify everything before publishing. Never overwrite an existing export.
    require(not any((destination / name).exists() for name in (dev, ev, "comparison.json")), "output already exists")
    for name, source_name in ((dev, combined), (ev, evaluation)):
        target = destination / name
        target.mkdir()
        for file_name, payload in external[source_name][2].items():
            with (target / file_name).open("xb") as stream:
                stream.write(payload)
    write_json(destination / "comparison.json", comparison)
    return comparison


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="Directory of local GigaChat runs")
    parser.add_argument("--results-dir", required=True, type=Path, help="Directory containing the four local baselines")
    args = parser.parse_args()
    build(args.source, args.results_dir)


if __name__ == "__main__":
    main()
