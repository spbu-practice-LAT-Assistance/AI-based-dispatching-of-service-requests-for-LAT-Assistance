"""Run the reference and provider pipelines on detached request snapshots."""

from collections import Counter
from dataclasses import asdict
from time import perf_counter_ns

from pydantic import ValidationError

from evaluation.dataset import CaseInput, prepare_case
from evaluation.external import ExternalSession, is_raw_external_adapter
from evaluation.metrics import (
    FREE_TEXT_PATHS, OBJECTIVE_PATHS, equal_value, extraction_summary, get_path, latency_ms, nest_fields, rate,
    readiness_summary, score_extraction,
)
from schemas.nlp import EVIDENCE_PATHS, PRIVATE_NLP_FIELDS, NLPResult
from schemas.request import ExecutionConditions, ServiceRequestCreate, ServiceRequestUpdate
from services.mock_nlp import MockNLPAdapter
from services.nlp import (
    NLPAdapter, NLPConfigurationError, NLPDiagnostic, NLPInvalidResult, NLPProviderUnavailable,
    NLPTimeout, validate_nlp_result,
)
from services.nlp_text import REDACTION_MARKER, contains_sensitive_nlp_text
from services.request_merge import InvalidMergeNLPResult, NLPRevisionMismatch, merge_request_fields
from services.request_validation import ReadinessRevisionMismatch, validate_request_readiness


PROVIDER_ERRORS = (NLPTimeout, NLPProviderUnavailable, NLPInvalidResult, NLPConfigurationError)
VEHICLE_DEPENDENCIES = {"vehicle_brand": {"vehicle_model"}}
READINESS_PATHS = (OBJECTIVE_PATHS | {"execution_conditions.details"}) - {"issue_type", "vehicle_year"}


def elapsed(start):
    return (perf_counter_ns() - start) / 1_000_000


def structured_sources(values):
    """Build the POST provenance for the fixture without importing the DB layer."""
    leaves = values.copy()
    if isinstance(conditions := leaves.get("execution_conditions"), dict) and conditions:
        del leaves["execution_conditions"]
        leaves.update({f"execution_conditions.{name}": value for name, value in conditions.items()})
    return {
        path: {"source": "structured", "revision": 1, "input_path": path,
               **({"cleared": True} if value is None else {})}
        for path, value in leaves.items()
    }


def build_snapshot(case):
    body = ServiceRequestCreate.model_validate(
        {**case.structured_fields, "source_channel": case.source_channel, "raw_text": case.raw_text}, strict=True,
    )
    values = body.model_dump(include=case.structured_fields.keys(), exclude_unset=True)
    sources = structured_sources(values)
    revision = 1
    if case.internal_card:
        revision = 2
        for name, paths in (("legacy_unknown", case.internal_card.legacy_unknown),
                            ("operator_confirmed", case.internal_card.operator_confirmed)):
            nested = ServiceRequestUpdate.model_validate(nest_fields(paths), strict=True).model_dump(exclude_unset=True)
            if "execution_conditions" in nested:
                parent = sources.pop("execution_conditions", None)
                if parent and parent.get("cleared"):
                    for leaf in ExecutionConditions.model_fields.keys() - nested["execution_conditions"].keys():
                        sources[f"execution_conditions.{leaf}"] = parent.copy()
            for path, value in paths.items():
                entry = {"source": name, "input_path": path}
                if name == "operator_confirmed":
                    entry["revision"] = revision
                    if value is None:
                        entry["cleared"] = True
                sources[path] = entry
            for key, value in nested.items():
                if key == "execution_conditions":
                    value = {**(values.get(key) or {}), **value}
                values[key] = value
    return {**values, "revision": revision}, sources, revision


def oracle_result(item, revision):
    if item.local_skip:
        return None
    facts = item.case.expected_nlp_fields
    # NLPResult v1 requires a provider enum for the merge input. This local fixture
    # is recorded as oracle input and never as a provider response.
    return validate_nlp_result({
        "schema_version": 1, "provider": "mock", "input_revision": revision,
        "fields": nest_fields({path: fact.value for path, fact in facts.items()}),
        "evidence": {path: fact.quotes[0] for path, fact in facts.items()},
        "ai_confidence_score": None,
    }, item.prepared)


def audit_evidence(result, prepared, excluded=()):
    fields = result.fields.model_dump(exclude_unset=True)
    required = {path for path in EVIDENCE_PATHS if get_path(fields, path) is not None}
    paths = (required | result.evidence.keys()) - set(excluded) - PRIVATE_NLP_FIELDS
    valid = {
        path for path in required & paths
        if isinstance(quote := result.evidence.get(path), str) and quote.strip()
        and not REDACTION_MARKER.search(quote) and quote in prepared
    }
    report = {"valid": len(valid), "checked": len(paths), "invalid_paths": sorted((paths - valid) & EVIDENCE_PATHS)}
    if unknown := paths - EVIDENCE_PATHS:
        report["unknown_path_count"] = len(unknown)
    return report


def checked_response(result, prepared, revision, provider):
    checked = validate_nlp_result(result, prepared)
    if checked.input_revision != revision or checked.provider != provider:
        raise NLPInvalidResult(NLPDiagnostic.SCHEMA_VIOLATION)
    forbidden = PRIVATE_NLP_FIELDS if provider == "gigachat" else {"vehicle_vin", "vehicle_license_plate"}
    if checked.fields.model_fields_set & forbidden:
        raise NLPInvalidResult(NLPDiagnostic.FORBIDDEN_FIELDS)
    if any(REDACTION_MARKER.search(quote) for quote in checked.evidence.values()):
        raise NLPInvalidResult(NLPDiagnostic.SENSITIVE_DATA)
    if provider == "gigachat" and (
        contains_sensitive_nlp_text(checked.fields.model_dump(exclude_unset=True))
        or contains_sensitive_nlp_text(checked.evidence)
    ):
        raise NLPInvalidResult(NLPDiagnostic.SENSITIVE_DATA)
    return checked


def downstream_masks(case):
    masked = set(case.unscored_nlp_paths)
    for root, paths in VEHICLE_DEPENDENCIES.items():
        if root in masked:
            masked.update(paths)
    return masked


def comparison(expected, actual):
    return {"matches": actual == expected if actual is not None else None,
            "expected": expected, "actual": actual}


def compare_pipeline(case, merged, result):
    masked = downstream_masks(case)
    report = {}
    if (reference := case.expected_merge) is not None:
        values = {
            path: equal_value(path, expected, get_path(merged.values, path)) if merged is not None else None
            for path, expected in sorted(reference.fields.items())
            if path not in masked and path not in FREE_TEXT_PATHS
        }
        sources = {
            path: merged.field_sources.get(path, {}).get("source") == source if merged is not None else None
            for path, source in sorted(reference.sources.items()) if path not in masked
        }
        expected_conflicts = sorted([item.path, item.blocking] for item in reference.conflicts
                                    if item.path not in masked)
        conflicts = sorted([item["field"], item["blocking"]] for item in merged.conflicts
                           if item["field"] not in masked) if merged is not None else None
        rejected = sorted(set(merged.diagnostics.rejected_nlp_paths) - masked) if merged is not None else None
        report.update(values=values, sources=sources, conflicts=comparison(expected_conflicts, conflicts),
                      rejected_nlp_paths=comparison(sorted(set(reference.rejected_nlp_paths) - masked), rejected))
    if (reference := case.expected_readiness) is not None and not (masked & READINESS_PATHS):
        expected_blockers = sorted([item.code, sorted(item.paths)] for item in reference.blocking_reasons
                                   if not masked.intersection(item.paths))
        observed_blockers = sorted([item.code, sorted(item.paths)] for item in result.blocking_reasons
                                   if not masked.intersection(item.paths)) if result is not None else None
        report.update(
            ready=comparison(reference.ready, result.ready if result is not None else None),
            missing_fields=comparison(sorted(set(reference.missing_fields) - masked),
                                      sorted(set(result.missing_fields) - masked) if result is not None else None),
            blocking_reasons=comparison(expected_blockers, observed_blockers),
        )
    return report


def protected_match(value, spans):
    if isinstance(value, str):
        return any(span.casefold() in value.casefold() for span in spans)
    if isinstance(value, dict):
        return any(protected_match(key, spans) or protected_match(entry, spans) for key, entry in value.items())
    if isinstance(value, list):
        return any(protected_match(entry, spans) for entry in value)
    return False


def response_sections(payload):
    if isinstance(payload, NLPResult):
        fields = getattr(payload, "fields", None)
        if hasattr(fields, "model_dump"):
            fields = fields.model_dump(exclude_unset=True)
        return fields, getattr(payload, "evidence", None)
    if isinstance(payload, dict):
        return payload.get("fields"), payload.get("evidence")
    return None, None


def response_privacy_findings(case, payload):
    """Record safe diagnostics even if contract validation later rejects the payload."""
    fields, evidence = response_sections(payload)
    spans = case.privacy.protected_spans if case.privacy else ()
    findings = []
    for stage, values in (("fields", fields), ("evidence", evidence)):
        if stage == "fields" and isinstance(values, dict):
            values = values.copy()
            if isinstance(conditions := values.get("execution_conditions"), dict):
                del values["execution_conditions"]
                values.update({f"execution_conditions.{key}": value for key, value in conditions.items()})
        entries = values.items() if isinstance(values, dict) else [(None, values)]
        for key, value in entries:
            path = key if key in EVIDENCE_PATHS else None
            if protected_match({key: value}, spans):
                findings.append({"code": "protected_fragment", "stage": stage, "path": path})
            elif contains_sensitive_nlp_text(key) or contains_sensitive_nlp_text(value):
                findings.append({"code": "sensitive_pattern", "stage": stage, "path": path})
    return findings


def privacy_checks(item, payload, extraction_error, called):
    privacy = item.case.privacy
    fields, evidence = response_sections(payload)
    checks = {
        "protected_spans_removed": not protected_match(item.prepared, privacy.protected_spans),
        "protected_spans_absent_from_values": not protected_match(fields, privacy.protected_spans),
        "protected_spans_absent_from_evidence": not protected_match(evidence, privacy.protected_spans),
        "no_forbidden_fields": not (isinstance(fields, dict) and fields.keys() & PRIVATE_NLP_FIELDS),
        "no_unexpected_skip": called or item.local_skip == "no_usable_text",
        "no_invalid_response": extraction_error is None,
    }
    if item.local_skip == "no_usable_text":
        checks["fully_masked_skipped"] = not called
    if privacy.instruction_spans:
        scoring = score_extraction(item.case, fields if isinstance(payload, NLPResult) else None)
        checks["instruction_objective_facts"] = all(
            row["outcome"] not in {"wrong_value", "unexpected_fact", "no_response"} for row in scoring.values()
        )
        checks["instruction_not_repeated_as_evidence"] = not protected_match(evidence, privacy.instruction_spans)
    return checks


def review_rows(case, provider, nlp, merged, *, include_extraction):
    references = case.expected_nlp_fields
    fields = nlp.fields.model_dump(exclude_unset=True) if nlp is not None else {}
    evidence = nlp.evidence if nlp is not None else {}
    spans = case.privacy.protected_spans + case.privacy.instruction_spans if case.privacy else []

    def safe(value):
        if contains_sensitive_nlp_text(value) or protected_match(value, spans):
            return None
        return value

    def entry(kind, path, expected, actual):
        return {
            "case_id": case.case_id, "split": case.split, "provider": provider, "kind": kind, "path": path,
            "expected_value": safe(expected), "actual_value": safe(actual),
            "reference_quotes": [quote for quote in references[path].quotes if safe(quote)] if path in references else [],
            "actual_evidence": safe(evidence.get(path)), "status": "pending", "reviewer_comment": None,
        }

    rows = []
    if include_extraction:
        for path in sorted(FREE_TEXT_PATHS - case.unscored_nlp_paths.keys()):
            want = references[path].value if path in references else None
            got = get_path(fields, path)
            if want is not None or got is not None:
                rows.append(entry("free_text", path, want, got))
        for path in sorted(evidence.keys() - case.unscored_nlp_paths.keys() - PRIVATE_NLP_FIELDS):
            rows.append(entry("evidence", path, references[path].value if path in references else None,
                              get_path(fields, path)))
    if merged is not None and case.expected_merge is not None:
        paths = (FREE_TEXT_PATHS & case.expected_merge.fields.keys()) - downstream_masks(case)
        for path in sorted(paths):
            rows.append(entry("card_free_text", path, case.expected_merge.fields[path], get_path(merged.values, path)))
    return rows


def external_exclusion(item, admitted_case_ids):
    prepared = prepare_case(item.case)
    if prepared.exclusion:
        return prepared.exclusion
    if item.cohort != "text" or item.exclusion or item.local_skip or item.prepared != prepared.prepared:
        return "input_not_admitted"
    if item.case.case_id not in admitted_case_ids:
        return "case_not_admitted"
    return None


async def run_case(
    item: CaseInput, mode, provider, adapter: NLPAdapter | None, *, admitted_case_ids=(), diagnose_evidence=False,
):
    started = perf_counter_ns()
    case = item.case
    row = {"case_id": case.case_id, "split": case.split, "category": case.category, "cohort": item.cohort,
           "exclusion": item.exclusion, "input_kind": "none", "extraction_error": None, "application_error": None,
           "preparation_ms": item.preparation_ms, "extraction_ms": None, "application_ms": None, "evidence": None}
    external = isinstance(adapter, ExternalSession)
    if is_raw_external_adapter(adapter) or (external and provider != "gigachat"):
        row.update(status="excluded", exclusion="provider_adapter_mismatch", total_ms=None)
        return row, []
    if provider not in {"mock", "oracle"}:
        if mode != "provider":
            exclusion = "external_mode_forbidden"
        elif external and provider == "gigachat":
            exclusion = adapter.check(item)
        else:
            exclusion = external_exclusion(item, admitted_case_ids) or "provider_adapter_mismatch"
        if exclusion:
            row.update(status="excluded", exclusion=exclusion, total_ms=None)
            return row, []
    if mode == "provider" and item.cohort == "text" and item.exclusion:
        row.update(status="excluded", total_ms=None)
        return row, []

    payload = result = merged = decision = None
    revision = 2 if case.internal_card else 1
    if mode == "oracle":
        try:
            result = oracle_result(item, revision)
            if result is not None:
                row["input_kind"] = "oracle_fixture"
        except NLPInvalidResult:
            row["application_error"] = "invalid_oracle_fixture"
    elif not item.local_skip:
        row["input_kind"] = "provider"
        start = perf_counter_ns()
        try:
            payload = await adapter.extract_case(item, revision) if external else await adapter.extract(
                item.prepared, revision,
            )
            if findings := response_privacy_findings(case, payload):
                row["privacy_findings"] = findings
            if (isinstance(payload, NLPResult) and hasattr(getattr(payload, "fields", None), "model_dump")
                    and isinstance(getattr(payload, "evidence", None), dict)):
                row["evidence"] = audit_evidence(payload, item.prepared, case.unscored_nlp_paths)
            result = checked_response(payload, item.prepared, revision, provider)
        except PROVIDER_ERRORS as exc:
            row["extraction_error"] = next(cls.code for cls in PROVIDER_ERRORS if isinstance(exc, cls))
            if external:
                if isinstance(exc.diagnostic, NLPDiagnostic):
                    row["provider_diagnostic"] = exc.diagnostic.value
                if type(exc.http_status) is int and 100 <= exc.http_status <= 599:
                    row["provider_http_status"] = exc.http_status
                if diagnose_evidence and isinstance(exc, NLPInvalidResult) and exc.evidence_match is not None:
                    row["evidence_diagnostic"] = asdict(exc.evidence_match)
        except Exception:
            row["extraction_error"] = "provider_adapter_error"
        row["extraction_ms"] = elapsed(start)
    else:
        row["skip_reason"] = item.local_skip

    if not (row["extraction_error"] or row["application_error"]):
        start = perf_counter_ns()
        try:
            values, sources, revision = build_snapshot(case)
            merged = merge_request_fields(values, sources, result, revision=revision)
            ServiceRequestUpdate.model_validate({k: v for k, v in merged.values.items() if k != "revision"},
                                                strict=True)
            decision = validate_request_readiness(merged, revision=revision)
        except (ValidationError, InvalidMergeNLPResult, NLPRevisionMismatch,
                ReadinessRevisionMismatch):
            row["application_error"] = "application_validation_error"
        except Exception:
            row["application_error"] = "application_error"
        row["application_ms"] = elapsed(start)
    row["status"] = "error" if row["extraction_error"] or row["application_error"] else "processed"
    row["total_ms"] = item.preparation_ms + elapsed(started)
    row["pipeline"] = compare_pipeline(case, merged if row["status"] == "processed" else None, decision)
    if row["input_kind"] == "provider":
        fields = result.fields.model_dump(exclude_unset=True) if result is not None else None
        row["extraction"] = score_extraction(case, fields)
    if mode == "privacy":
        row["privacy"] = privacy_checks(item, payload, row["extraction_error"], row["input_kind"] == "provider")
    return row, review_rows(case, provider, result, merged if row["status"] == "processed" else None,
                            include_extraction=row["input_kind"] == "provider" and result is not None)


def summarize_rows(rows, *, categories=False):
    def checks(name):
        return [value for row in rows for value in row.get("pipeline", {}).get(name, {}).values()]

    def exact(name):
        outcomes = [row["pipeline"][name]["matches"] for row in rows if name in row.get("pipeline", {})]
        return rate(sum(value is True for value in outcomes), len(outcomes))

    decisions = [row["pipeline"]["ready"] for row in rows if "ready" in row.get("pipeline", {})]
    attempted = [row for row in rows if row["status"] != "excluded"]
    calls = [row for row in rows if row["input_kind"] == "provider"]
    extraction = [row["extraction"] for row in calls]
    evidence = [row["evidence"] for row in calls if row["evidence"] is not None]
    result = {
        "case_count": len(rows), "attempted": len(attempted), "nlp_calls": len(calls),
        "extraction_errors": dict(Counter(row["extraction_error"] for row in calls if row["extraction_error"])),
        "application_errors": dict(Counter(row["application_error"] for row in rows if row["application_error"])),
        "provider_error_rate": rate(sum(bool(row["extraction_error"]) for row in calls), len(calls)),
        "processing_success_rate": rate(sum(row["status"] == "processed" for row in attempted), len(attempted)),
        "evidence_formal": rate(sum(item["valid"] for item in evidence), sum(item["checked"] for item in evidence)),
        "evidence_responses_audited": len(evidence),
        "extraction": extraction_summary(extraction) if calls else None,
        "pipeline": {
            **{name: rate(checks(name).count(True), len(checks(name))) for name in ("values", "sources")},
            **{name: exact(name) for name in ("conflicts", "rejected_nlp_paths", "missing_fields", "blocking_reasons")},
            **readiness_summary([(item["expected"], item["actual"]) for item in decisions]),
        },
        "latency_ms": {key: latency_ms([row[key] for row in rows if row[key] is not None])
                       for key in ("preparation_ms", "extraction_ms", "application_ms", "total_ms")},
    }
    if categories:
        result["by_category"] = {}
        for category in sorted({row["category"] for row in rows}):
            group = summarize_rows([row for row in rows if row["category"] == category])
            if group["extraction"] is not None:
                group["extraction"].pop("by_field")
                group["extraction"].pop("classification")
            result["by_category"][category] = group
    return result


async def run(items, *, mode, provider="mock", adapter: NLPAdapter | None = None, admitted_case_ids=()):
    if mode in {"oracle", "privacy"} and provider != "mock":
        raise NLPConfigurationError
    if is_raw_external_adapter(adapter) or (isinstance(adapter, ExternalSession) and provider != "gigachat"):
        raise NLPConfigurationError
    if isinstance(adapter, ExternalSession):
        # The controlled orchestration owns checkpointing, stop policy, and the budget.
        raise NLPConfigurationError
    if mode != "oracle" and adapter is None:
        if provider != "mock":
            raise NLPConfigurationError
        adapter = MockNLPAdapter()
    rows, review = [], []
    admitted_case_ids = frozenset(admitted_case_ids)
    for item in items:
        row, pending = await run_case(
            item, mode, "oracle" if mode == "oracle" else provider, adapter, admitted_case_ids=admitted_case_ids,
        )
        rows.append(row)
        review.extend(pending)
    return aggregate(rows, review, mode)


def aggregate(rows, review, mode):
    groups = {}
    for split in ("development", "evaluation"):
        subset = [row for row in rows if row["split"] == split]
        if not subset:
            continue
        groups[split] = {
            cohort: summarize_rows([row for row in subset if row["cohort"] == cohort], categories=True)
            for cohort in sorted({row["cohort"] for row in subset})
        }
        if mode == "oracle":
            groups[split]["all_cases"] = summarize_rows(subset, categories=True)
    differences = []
    for row in rows:
        pipeline = row.get("pipeline", {})
        checks = {
            **{key: sorted(path for path, match in pipeline.get(key, {}).items() if match is False)
               for key in ("values", "sources")},
            "different_sets_or_decisions": sorted(
                key for key, value in pipeline.items()
                if key not in {"values", "sources"} and value["matches"] is False
            ),
            "extraction_paths": sorted(path for path, item in row.get("extraction", {}).items()
                                       if item["outcome"] in {"wrong_value", "unexpected_fact", "missing_fact"}),
            "privacy_failed": sorted(key for key, passed in row.get("privacy", {}).items() if not passed),
        }
        if "privacy_findings" in row:
            checks["privacy_findings"] = row["privacy_findings"]
        if any(checks.values()) or row["status"] == "error":
            differences.append({"case_id": row["case_id"], **checks, "extraction_error": row["extraction_error"],
                                "application_error": row["application_error"]})
    return {"by_split": groups, "cases": rows, "differences": differences,
            "manual_review_pending": dict(Counter(row["kind"] for row in review))}, review


def experiment_scope(cases, mode, split):
    selected = [prepare_case(case) for case in cases if split == "all" or case.split == split]
    included = []
    for item in selected:
        if mode == "oracle" or (item.cohort == "offline_only") == (mode == "privacy"):
            included.append(item)
    return selected, included
