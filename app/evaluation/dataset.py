"""Load the pinned corpus and prepare the common text cohort."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter_ns

from schemas.evaluation import EvaluationCase, EvaluationDataset
from services.nlp_text import contains_sensitive_nlp_text, minimize_nlp_text, unmasked_segments


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATASET = ROOT / "mock_data/evaluation/module1_cases.json"
CORPUS_SHA256 = "8fe10acac9ce25eae09b94367f27251814982f4427fea09f599d85507c602fba"


def unique_object(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate_json_key")
    return result


def reject_constant(_):
    raise ValueError("nonfinite_json_value")


def load_dataset(path: Path, expected_sha256: str = CORPUS_SHA256) -> tuple[EvaluationDataset, str]:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256:
        raise ValueError("corpus_sha256_mismatch")
    text = raw.decode("utf-8")
    json.loads(text, object_pairs_hook=unique_object, parse_constant=reject_constant)
    return EvaluationDataset.model_validate_json(text), digest


@dataclass(frozen=True)
class CaseInput:
    case: EvaluationCase
    cohort: str
    prepared: str
    local_skip: str | None
    exclusion: str | None
    preparation_ms: float


def prepare_case(case: EvaluationCase) -> CaseInput:
    started = perf_counter_ns()
    prepared = minimize_nlp_text(case.raw_text or "")
    segments = unmasked_segments(prepared)
    if not case.raw_text:
        local_skip = "no_text"
    elif not any(char.isalnum() for segment in segments for char in segment):
        local_skip = "no_usable_text"
    else:
        local_skip = None

    if case.privacy and case.privacy.external_policy == "offline_only":
        cohort, exclusion = "offline_only", "offline_only"
    elif not case.raw_text:
        cohort, exclusion = "structured", "no_text"
    else:
        cohort, exclusion = "text", local_skip
        if not exclusion and contains_sensitive_nlp_text(segments):
            exclusion = "residual_sensitive_pattern"
    return CaseInput(case, cohort, prepared, local_skip, exclusion, (perf_counter_ns() - started) / 1_000_000)
