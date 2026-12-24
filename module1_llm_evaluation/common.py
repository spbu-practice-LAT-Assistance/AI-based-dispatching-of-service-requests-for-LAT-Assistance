"""Detached evaluation using the actual MS1 functions, without service calls."""
import os
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from dataclasses import asdict, replace
import json

ROOT = Path(__file__).resolve().parents[1]
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'app'))
os.environ['DATABASE_URL'] = 'postgresql+asyncpg://offline:offline@localhost/offline'
from evaluation.runner import build_snapshot, structured_sources
from evaluation.metrics import nest_fields, get_path, score_extraction, normalize_objective
from schemas.evaluation import SCORED_NLP_PATHS
from schemas.nlp import NLPResult, PRIVATE_NLP_FIELDS
from schemas.request import ServiceRequestCreate, ServiceRequestUpdate, SourceChannelEnum
from services.request_merge import merge_request_fields
from services.request_validation import validate_request_readiness
from services.request_processing import validate_field_sources, _validate_database_values, _WRITABLE_FIELDS, _COORDINATES, _parse_field_sources, ProcessingResultInvalid
from services.nlp_semantics import contradicted_nlp_paths, without_contradicted_facts
from services.request_dispatch import check_dispatch_readiness, build_dispatch_snapshot, check_route_readiness, DispatchError
from models.request import RequestStatus
from services.nlp import validate_nlp_result
from services.mock_nlp import reconcile_intake_fields
from services.nlp_text import minimize_nlp_text, contains_sensitive_nlp_text
from schemas.parse_storage import StoredParseResult


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, default=str)


def case_object(case):
    return SimpleNamespace(**{**case, 'source_channel': SourceChannelEnum("chat"), 'internal_card': None,
        'expected_nlp_fields': {p: SimpleNamespace(**f) for p, f in case['expected_nlp_fields'].items()},
        'unscored_nlp_paths': {}})


def pipeline(case, result):
    card = case_object(case)
    values, sources, revision = build_snapshot(card)
    values = {**dict.fromkeys((*_WRITABLE_FIELDS, *_COORDINATES)), **values, "raw_text": case["raw_text"]}
    _parse_field_sources(sources)
    contradicted = contradicted_nlp_paths(result, case['raw_text']) if result is not None else frozenset()
    merged = merge_request_fields(values, sources, result, revision=revision, contradicted_nlp=contradicted)
    if result is not None:
        result = without_contradicted_facts(result, contradicted)
    if any(merged.values.get(name) != values[name] for name in _COORDINATES):
        raise ProcessingResultInvalid
    validated_fields = ServiceRequestUpdate.model_validate({name: merged.values.get(name) for name in (*_WRITABLE_FIELDS, *_COORDINATES)}, strict=True)
    updates = validated_fields.model_dump(mode='json', include=set(_WRITABLE_FIELDS), exclude_unset=True)
    merged = replace(merged, values={**merged.values, **updates})
    validate_field_sources(merged.field_sources, revision, result)
    decision = validate_request_readiness(merged, revision=revision)
    blockers = [asdict(b) for b in decision.blocking_reasons]
    stored = StoredParseResult.model_validate({'storage_version':1,'nlp_result':result,'readiness':{'checked_revision':revision,'ready':decision.ready,'blocking_reasons':blockers}}).model_dump(mode='json', exclude_unset=True)
    _validate_database_values(updates, merged.field_sources, merged.conflicts, decision.missing_fields, stored)
    status = RequestStatus.PARSED if decision.ready else RequestStatus.NEEDS_CLARIFICATION
    attrs = dict.fromkeys((*_WRITABLE_FIELDS, 'location_lat','location_lon','destination_lat','destination_lon'))
    attrs.update(merged.values)
    attrs.update(id=uuid.uuid4(), status=status, validated_revision=revision, parsed_data=stored, field_sources=merged.field_sources, conflicts=merged.conflicts, missing_fields=decision.missing_fields, assigned_contractor_id=None, processing_error=None, attempt_id=None, attempt_started_at=None, attempt_expires_at=None)
    request = SimpleNamespace(**attrs)
    dispatch = False
    dispatch_reason = None
    try:
        check_dispatch_readiness(request)
        check_route_readiness(build_dispatch_snapshot(request))
        dispatch = True
    except DispatchError as exc:
        dispatch_reason = exc.code.value
    return {'normalized_card': {k:v for k,v in merged.values.items() if k != 'raw_text'}, 'field_sources':merged.field_sources,'conflicts':merged.conflicts,'rejected_paths':merged.diagnostics.rejected_nlp_paths,'contradicted_paths':sorted(contradicted),'missing_fields':decision.missing_fields,'blocking_reasons':blockers,'parse_status':status.value,'ready':decision.ready,'dispatch':dispatch,'dispatch_reason':dispatch_reason,'clarification':status==RequestStatus.NEEDS_CLARIFICATION or dispatch_reason=='route_geometry_required'}


def reconcile(result, prepared):
    data = result.model_dump(exclude_unset=True)
    reconcile_intake_fields(prepared, data['fields'], data['evidence'])
    return validate_nlp_result(data, prepared)
