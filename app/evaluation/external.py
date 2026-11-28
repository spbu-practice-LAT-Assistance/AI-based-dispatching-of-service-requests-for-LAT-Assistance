"""Controlled orchestration around the existing GigaChat NLP adapter."""

import asyncio
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from evaluation.admission import ApprovedPlan, ExternalError, json_sha256, sha256
from evaluation.checkpoint import (
    CHECKPOINT, STATE_VERSION, atomic_json, atomic_text, identity, locked_directory, read_checkpoint, write_checkpoint,
)
from evaluation.dataset import ROOT
from evaluation.reporting import markdown
from services.nlp import NLPConfigurationError, NLPDiagnostic


MODEL = "GigaChat-2-Max"
SCOPE = "GIGACHAT_API_B2B"
EVIDENCE_DIAGNOSTIC_CASES = frozenset({"m1-001", "m1-027"})
POLICY = {"concurrency": 1, "benchmark_retries": 0, "consecutive_errors": 2,
          "adapter_retry": "single_refresh_and_retry_on_401", "never_repeat_started_cases": True}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def is_raw_external_adapter(adapter):
    # A constructed GigaChat adapter necessarily has its class module loaded.
    module = sys.modules.get("services.gigachat")
    cls = getattr(module, "GigaChatNLPAdapter", None)
    return cls is not None and (
        isinstance(adapter, cls) or isinstance(getattr(getattr(adapter, "extract", None), "__self__", None), cls)
    )


def validate_settings(settings):
    from nlp_config import GIGACHAT_AUTH_URL, GIGACHAT_BASE_URL

    if settings.NLP_PROVIDER != "gigachat" or settings.GIGACHAT_MODEL != MODEL:
        raise ExternalError("unsupported_gigachat_model")
    if settings.GIGACHAT_SCOPE != SCOPE:
        raise ExternalError("unexpected_gigachat_scope")
    if (settings.GIGACHAT_BASE_URL.rstrip("/") not in {GIGACHAT_BASE_URL, GIGACHAT_BASE_URL + "/v1"}
            or settings.GIGACHAT_AUTH_URL != GIGACHAT_AUTH_URL
            or not 0 < settings.GIGACHAT_TIMEOUT_SECONDS <= 120):
        raise ExternalError("nlp_configuration_error")


def load_settings():
    from nlp_config import NLPSettings

    try:
        # Even authorized runs receive settings from their process environment.
        return NLPSettings(_env_file=None, NLP_PROVIDER="gigachat")
    except ValueError:
        raise ExternalError("nlp_configuration_error") from None


def ca_path(settings, transport=None):
    if not settings.GIGACHAT_CA_BUNDLE:
        if transport is None:
            raise ExternalError("ca_bundle_required")
        return None
    certificate = Path(settings.GIGACHAT_CA_BUNDLE).resolve()
    if certificate.suffix.lower() not in {".pem", ".crt", ".cer"}:
        raise ExternalError("invalid_ca_bundle")
    return certificate


def external_metadata(metadata, plan, settings, transport):
    from services.gigachat_prompt import PROMPT_VERSION, SYSTEM_PROMPT
    from services.gigachat_response import response_format

    validate_settings(settings)
    certificate = ca_path(settings, transport)
    bundle_hash = sha256(certificate.read_bytes()) if certificate else None
    return {
        **metadata,
        "provider_model": settings.GIGACHAT_MODEL,
        "provider_implementation": "services.gigachat.GigaChatNLPAdapter",
        "provider_implementation_sha256": sha256((ROOT / "app/services/gigachat.py").read_bytes()),
        "prompt": {"version": PROMPT_VERSION, "sha256": sha256(SYSTEM_PROMPT.encode())},
        "transport_schema_sha256": json_sha256(response_format()),
        "provider_configuration": {
            "scope": settings.GIGACHAT_SCOPE, "base_url": settings.GIGACHAT_BASE_URL.rstrip("/").removesuffix("/v1"),
            "auth_url": settings.GIGACHAT_AUTH_URL, "timeout_seconds": settings.GIGACHAT_TIMEOUT_SECONDS,
            "tls_verification": True, "ca_bundle_sha256": bundle_hash, "max_output_tokens": 2048,
        },
        "admission_manifest_sha256": plan.manifest_sha256,
        "preparation_sha256": plan.preparation_sha256,
        "external_policy": POLICY,
        "usage": None,
    }


class ExternalSession:
    """Bind an approved plan to the concrete production adapter and its call budget."""

    def __init__(self, plan, adapter, available_ids):
        from services.gigachat import GigaChatNLPAdapter

        if type(plan) is not ApprovedPlan or type(adapter) is not GigaChatNLPAdapter:
            raise ExternalError("provider_adapter_mismatch")
        if adapter._model != MODEL:
            raise ExternalError("unsupported_gigachat_model")
        self.plan = plan
        self._adapter = adapter
        self._remaining_ids = set(available_ids)
        if self._remaining_ids - set(plan.case_ids) or len(self._remaining_ids) > plan.max_calls:
            raise ExternalError("invalid_case_selection")

    def check(self, item):
        if reason := self.plan.check(item):
            return reason
        if item.case.case_id not in self._remaining_ids:
            return "case_not_available"
        return None

    async def extract_case(self, item, revision):
        if self.check(item):
            raise NLPConfigurationError
        self._remaining_ids.remove(item.case.case_id)
        return await self._adapter.extract(item.prepared, revision)


@asynccontextmanager
async def open_session(plan, settings, available_ids, transport, *, allow_external=False):
    from services.nlp_factory import create_nlp_adapter

    if transport is None and allow_external is not True:
        raise ExternalError("external_permission_required")
    validate_settings(settings)
    if certificate := ca_path(settings, transport):
        settings = settings.model_copy(update={"GIGACHAT_CA_BUNDLE": str(certificate)})
    async with create_nlp_adapter(settings, transport=transport) as adapter:
        yield ExternalSession(plan, adapter, available_ids)


def stop_reason(row):
    code = row.get("extraction_error")
    status = row.get("provider_http_status")
    if status in {401, 403}:
        return "authorization_rejected"
    if status == 402:
        return "payment_required"
    if status == 429:
        return "rate_limited"
    if code == "nlp_configuration_error":
        return code
    if row.get("provider_diagnostic") == NLPDiagnostic.SENSITIVE_DATA or row.get("privacy_findings"):
        return "sensitive_response"
    return None


def save_external_report(directory, state):
    from evaluation.runner import aggregate

    ordered = [state["entries"].get(case_id) for case_id in state["case_ids"]]
    completed = [entry for entry in ordered if entry and entry["state"] == "completed"]
    uncertain = [case_id for case_id, entry in zip(state["case_ids"], ordered, strict=True)
                 if entry and entry["state"] == "started"]
    not_started = [case_id for case_id, entry in zip(state["case_ids"], ordered, strict=True) if entry is None]
    rows = [entry["row"] for entry in completed]
    review = [item for entry in completed for item in entry["review"]]
    results, _ = aggregate(rows, review, "provider")
    metadata = {
        **state["metadata"], "started_at_utc": state["started_at_utc"], "finished_at_utc": state["finished_at_utc"],
        "completeness": "complete" if len(completed) == len(ordered) else "partial",
        "stop_reason": state["stop_reason"], "max_calls": state["max_calls"],
    }
    execution = {
        "planned": len(ordered), "started": len(state["entries"]), "completed": len(completed),
        "valid_responses": sum(not row["extraction_error"] for row in rows),
        "technical_errors": sum(row["status"] == "error" for row in rows),
        "without_decision_on_completed": sum(
            "ready" in row["pipeline"] and row["pipeline"]["ready"]["actual"] is None for row in rows
        ),
        "without_decision": len(state["readiness_case_ids"]) - sum(
            "ready" in row["pipeline"] and row["pipeline"]["ready"]["actual"] is not None for row in rows
        ),
        "not_executed": len(not_started), "not_executed_case_ids": not_started,
        "uncertain": len(uncertain), "uncertain_case_ids": uncertain,
    }
    report = {"metadata": metadata, "execution": execution, **results}
    atomic_json(directory / "report.json", report)
    atomic_json(directory / "manual-review.json", review)
    atomic_text(directory / "report.md", markdown(report))
    return report


async def execute_external(plan, items, metadata, directory, *, resume=False, settings=None, transport=None,
                           allow_external=False, diagnose_evidence=False):
    from evaluation.runner import compare_pipeline, run_case

    if transport is None and allow_external is not True:
        raise ExternalError("external_permission_required")
    if (type(plan) is not ApprovedPlan or tuple(item.case.case_id for item in items) != plan.case_ids
            or not 0 < len(items) <= plan.max_calls or any(plan.check(item) for item in items)):
        raise ExternalError("admission_mismatch")
    if (metadata["run_parameters"]["mode"] != "provider" or metadata["run_parameters"]["provider"] != "gigachat"
            or metadata["run_parameters"]["split"] != plan.split
            or metadata["scope"]["included_case_ids"] != list(plan.case_ids)):
        raise ExternalError("provider_adapter_mismatch")
    if diagnose_evidence and (
        resume or plan.split != "development" or plan.max_calls > len(EVIDENCE_DIAGNOSTIC_CASES)
        or not set(plan.case_ids) <= EVIDENCE_DIAGNOSTIC_CASES
    ):
        raise ExternalError("invalid_evidence_diagnostic_scope")
    with locked_directory(directory, resume=resume):
        state_path = directory / CHECKPOINT
        previous = read_checkpoint(directory) if resume else None
        if previous and (previous["case_ids"] != list(plan.case_ids) or previous["max_calls"] != plan.max_calls):
            raise ExternalError("checkpoint_plan_mismatch")
        if previous and previous["finished_at_utc"] and all(
            previous["entries"].get(case_id, {}).get("state") == "completed" for case_id in plan.case_ids
        ):
            raise ExternalError("checkpoint_complete")
        settings = settings if settings is not None else load_settings()
        metadata = external_metadata(metadata, plan, settings, transport)
        if diagnose_evidence:
            metadata["external_policy"] = {**POLICY, "diagnose_evidence": True}
        signature = identity(metadata)
        if previous and previous["identity"] != signature:
            raise ExternalError("checkpoint_configuration_mismatch")
        state = previous or {
            "version": STATE_VERSION, "identity": signature, "metadata": metadata, "case_ids": list(plan.case_ids),
            "readiness_case_ids": [item.case.case_id for item in items if "ready" in compare_pipeline(item.case, None, None)],
            "max_calls": plan.max_calls, "entries": {}, "started_at_utc": utc_now(),
        }
        remaining = [item for item in items if item.case.case_id not in state["entries"]]
        state.update(finished_at_utc=None, stop_reason=None)
        write_checkpoint(state_path, state)
        consecutive_errors = 0
        try:
            if remaining:
                async with open_session(
                    plan, settings, [item.case.case_id for item in remaining], transport, allow_external=allow_external,
                ) as session:
                    for item in remaining:
                        case_id = item.case.case_id
                        if reason := session.check(item):
                            state["stop_reason"] = reason
                            break
                        state["entries"][case_id] = {"state": "started"}
                        write_checkpoint(state_path, state)
                        row, review = await run_case(
                            item, "provider", "gigachat", session, diagnose_evidence=diagnose_evidence,
                        )
                        if row["input_kind"] != "provider":
                            del state["entries"][case_id]
                            state["stop_reason"] = row["exclusion"]
                            break
                        state["entries"][case_id] = {"state": "completed", "row": row, "review": review}
                        write_checkpoint(state_path, state)
                        consecutive_errors = consecutive_errors + 1 if row["status"] == "error" else 0
                        if reason := stop_reason(row):
                            state["stop_reason"] = reason
                            break
                        if consecutive_errors >= POLICY["consecutive_errors"]:
                            state["stop_reason"] = "consecutive_technical_errors"
                            break
        except (asyncio.CancelledError, KeyboardInterrupt):
            state["stop_reason"] = "interrupted"
        except NLPConfigurationError:
            state["stop_reason"] = "nlp_configuration_error"
        if not state["stop_reason"] and any(entry["state"] == "started" for entry in state["entries"].values()):
            state["stop_reason"] = "uncertain_call"
        state["finished_at_utc"] = utc_now()
        write_checkpoint(state_path, state)
        return save_external_report(directory, state)


def combine_development(directories, output, admitted, manifest_hash, method_hash, corpus_hash):
    states = [read_checkpoint(directory) for directory in directories]
    if not states:
        raise ExternalError("missing_checkpoint")
    first = states[0]
    metadata = first["metadata"]
    if (metadata["run_parameters"]["split"] != "development" or metadata["provider_model"] != MODEL
            or metadata["external_policy"].get("diagnose_evidence")
            or metadata["admission_manifest_sha256"] != manifest_hash
            or metadata["method_sha256"] != method_hash or metadata["corpus_sha256"] != corpus_hash
            or any(state["identity"] != first["identity"] for state in states)):
        raise ExternalError("incompatible_checkpoints")
    entries = {}
    for state in states:
        if (not state["finished_at_utc"] or entries.keys() & state["entries"].keys()
                or state["entries"].keys() != set(state["case_ids"])
                or any(entry["state"] != "completed" for entry in state["entries"].values())):
            raise ExternalError("overlapping_or_incomplete_checkpoints")
        entries.update(state["entries"])
    if entries.keys() != admitted.keys():
        raise ExternalError("incomplete_development")
    state = {
        **first, "entries": entries, "case_ids": list(admitted), "max_calls": sum(s["max_calls"] for s in states),
        "readiness_case_ids": [case_id for s in states for case_id in s["readiness_case_ids"]],
        "started_at_utc": min(s["started_at_utc"] for s in states),
        "finished_at_utc": max(s["finished_at_utc"] for s in states), "stop_reason": None,
        "metadata": {**metadata, "scope": {**metadata["scope"], "included_case_ids": list(admitted)},
                     "source_batch_case_ids": [s["case_ids"] for s in states]},
    }
    state["metadata"]["scope"]["experiment_exclusions"] = metadata["scope"]["common_cohort_exclusions"]
    with locked_directory(output, resume=False):
        return save_external_report(output, state)
