"""Offline admission for a fixed corpus and the exact bytes to be sent."""

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from evaluation.dataset import (
    CORPUS_SHA256, DEFAULT_DATASET, ROOT, CaseInput, load_dataset, prepare_case, reject_constant, unique_object,
)
from evaluation.reporting import METHOD_VERSION, method_sha256
from services.nlp_text import minimize_nlp_text


MANIFEST_VERSION = 1
SPLITS = ("development", "evaluation")
_APPROVED = object()


class ExternalError(ValueError):
    """A fixed diagnostic suitable for the CLI and reports."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_sha256(data) -> str:
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False).encode())


def read_json(path: Path):
    path = path.resolve()
    if path.suffix != ".json":
        raise ExternalError("invalid_json_path")
    raw = path.read_bytes()
    return json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant), sha256(raw)


def preparation_sha256():
    return json_sha256({
        name: sha256((ROOT / "app" / name).read_bytes())
        for name in ("evaluation/admission.py", "evaluation/dataset.py", "services/nlp_text.py")
    })


def approved_corpus(path: Path, expected_sha256: str):
    if path.resolve() != DEFAULT_DATASET or expected_sha256 != CORPUS_SHA256:
        raise ExternalError("unapproved_corpus")
    return load_dataset(DEFAULT_DATASET, CORPUS_SHA256)


def preflight(dataset, digest, split):
    if digest != CORPUS_SHA256 or split not in SPLITS:
        raise ExternalError("invalid_preflight_scope")
    items = [prepare_case(case) for case in dataset.cases if case.split == split]
    exclusions = {item.case.case_id: item.exclusion or "unstable_preparation" for item in items
                  if item.exclusion or minimize_nlp_text(item.prepared) != item.prepared}
    return {
        "manifest_version": MANIFEST_VERSION,
        "corpus_sha256": digest,
        "corpus_version": dataset.schema_version,
        "method_version": METHOD_VERSION,
        "method_sha256": method_sha256(),
        "split": split,
        "preparation_sha256": preparation_sha256(),
        "potential_case_ids": [item.case.case_id for item in items if item.cohort == "text"],
        "admitted": {item.case.case_id: sha256(item.prepared.encode()) for item in items
                     if item.case.case_id not in exclusions},
        "excluded": exclusions,
    }, items


def load_admission(dataset, digest, split, path):
    supplied, file_hash = read_json(path)
    expected, items = preflight(dataset, digest, split)
    if not isinstance(supplied, dict) or supplied.get("split") != split:
        raise ExternalError("admission_split_mismatch")
    if json_sha256(supplied) != json_sha256(expected):
        raise ExternalError("admission_mismatch")
    return expected, file_hash, items


@dataclass(frozen=True)
class ApprovedPlan:
    split: str
    manifest_sha256: str
    preparation_sha256: str
    max_calls: int
    case_ids: tuple[str, ...]
    prepared_hashes: Mapping[str, str]
    case_hashes: Mapping[str, str]
    _approval: object = field(default=None, repr=False)

    def check(self, item: CaseInput):
        if self._approval is not _APPROVED:
            return "admission_not_confirmed"
        fresh = prepare_case(item.case)
        if fresh.exclusion:
            return fresh.exclusion
        if item.cohort != "text" or item.exclusion or item.local_skip or item.prepared != fresh.prepared:
            return "input_not_admitted"
        if minimize_nlp_text(item.prepared) != item.prepared:
            return "unstable_preparation"
        case_id = item.case.case_id
        if item.case.split != self.split or case_id not in self.case_ids:
            return "case_not_admitted"
        if (self.prepared_hashes[case_id] != sha256(item.prepared.encode())
                or self.case_hashes[case_id] != json_sha256(item.case.model_dump(mode="json"))
                or self.preparation_sha256 != preparation_sha256()):
            return "admission_mismatch"
        return None


def approve_plan(split, path, confirmation, requested_ids, max_calls):
    dataset, digest = load_dataset(DEFAULT_DATASET)
    if type(max_calls) is not int or max_calls <= 0:
        raise ExternalError("invalid_max_calls")
    manifest, file_hash, items = load_admission(dataset, digest, split, path)
    if confirmation != file_hash:
        raise ExternalError("admission_not_confirmed")
    admitted = manifest["admitted"]
    chosen = list(admitted) if requested_ids is None else requested_ids
    if not chosen or len(chosen) != len(set(chosen)) or set(chosen) - admitted.keys():
        raise ExternalError("invalid_case_selection")
    if len(chosen) > max_calls:
        raise ExternalError("max_calls_exceeded")
    selected = [item for item in items if item.case.case_id in chosen]
    plan = ApprovedPlan(
        split, file_hash, manifest["preparation_sha256"], max_calls,
        tuple(item.case.case_id for item in selected),
        MappingProxyType({case_id: admitted[case_id] for case_id in chosen}),
        MappingProxyType({item.case.case_id: json_sha256(item.case.model_dump(mode="json")) for item in selected}),
        _APPROVED,
    )
    return plan, items, selected
