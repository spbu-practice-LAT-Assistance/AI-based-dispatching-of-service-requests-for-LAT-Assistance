"""Own the short PostgreSQL transactions around a request's processing attempt."""

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Literal

from asyncpg import InterfaceError, PostgresError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.request import RequestStatus, ServiceRequest
from schemas.nlp import CONDITION_PATHS, NLPResult
from schemas.parse_storage import StoredParseResult
from schemas.request import ServiceRequestCreate, ServiceRequestResponse, ServiceRequestUpdate
from services.nlp_semantics import contradicted_nlp_paths, without_contradicted_facts
from services.request_history import record_status_transition
from services.request_intake import clear_validation
from services.request_merge import InvalidMergeNLPResult, NLPRevisionMismatch, merge_request_fields
from services.request_validation import ReadinessRevisionMismatch, validate_request_readiness


_STARTABLE_STATUSES = frozenset({
    RequestStatus.NEW, RequestStatus.NEEDS_CLARIFICATION, RequestStatus.PROCESSING_ERROR, RequestStatus.PARSED,
})
_MAX_NLP_TIMEOUT_SECONDS = 120
_ATTEMPT_COMPLETION_MARGIN = timedelta(seconds=15)
_MAX_ATTEMPT_DURATION = timedelta(seconds=_MAX_NLP_TIMEOUT_SECONDS) + _ATTEMPT_COMPLETION_MARGIN
_WRITABLE_FIELDS = (
    "service_type", "issue_type", "issue_description", "city", "location_address", "destination_address",
    "vehicle_category", "vehicle_brand", "vehicle_model", "vehicle_year", "vehicle_license_plate", "vehicle_vin",
    "execution_conditions", "equipment_requirements",
)
_COORDINATES = ("location_lat", "location_lon", "destination_lat", "destination_lon")
_SOURCE_PATHS = ServiceRequestCreate.model_fields.keys() | CONDITION_PATHS


class _FieldSource(BaseModel):
    model_config = ConfigDict(extra="allow", hide_input_in_errors=True)

    __pydantic_extra__: dict[str, JsonValue] = Field(init=False)
    source: Literal["structured", "operator_confirmed", "nlp", "system", "legacy_unknown"]
    revision: Annotated[int, Field(strict=True, gt=0)] | None = None
    input_path: str | None = None
    evidence_path: str | None = None
    cleared: StrictBool | None = None
    original_value: str | None = None


_FIELD_SOURCES = TypeAdapter(dict[str, _FieldSource])


class RequestProcessingError(Exception):
    code = "request_processing_error"

    def __init__(self) -> None:
        super().__init__(self.code)


class ProcessingRequestNotFound(RequestProcessingError):
    code = "request_not_found"


class ProcessingStorageUnavailable(RequestProcessingError):
    code = "storage_unavailable"


class ProcessingResultInvalid(RequestProcessingError):
    code = "result_validation_error"


class InvalidFieldSource(ProcessingResultInvalid):
    def __init__(self, path: str | None = None) -> None:
        self.paths = (path,) if path in _SOURCE_PATHS else ()
        super().__init__()


class AttemptConflictCode(StrEnum):
    NOT_PARSEABLE = "request_not_parseable"
    ACTIVE = "attempt_in_progress"
    INVALID_METADATA = "attempt_metadata_invalid"
    NOT_CURRENT = "attempt_not_current"


class ProcessingAttemptConflict(RequestProcessingError):
    def __init__(self, code: AttemptConflictCode) -> None:
        self.code = code
        super().__init__()


class ProcessingFailure(StrEnum):
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    PROVIDER_TIMEOUT = "provider_timeout"
    INVALID_NLP_RESULT = "invalid_nlp_result"
    NLP_CONFIGURATION_ERROR = "nlp_configuration_error"
    VALIDATION_ERROR = "result_validation_error"


@dataclass(frozen=True)
class AttemptKey:
    request_id: uuid.UUID
    attempt_id: uuid.UUID
    revision: int


@dataclass(frozen=True)
class AttemptSnapshot:
    key: AttemptKey
    started_at: datetime
    expires_at: datetime
    raw_text: str | None = field(repr=False)


async def _lock_request(db: AsyncSession, request_id: uuid.UUID) -> ServiceRequest | None:
    return await db.scalar(select(ServiceRequest).where(ServiceRequest.id == request_id).with_for_update())


async def _db_time(db: AsyncSession) -> datetime:
    # Unlike now(), clock_timestamp() advances while SELECT FOR UPDATE waits.
    return (await db.execute(select(func.clock_timestamp()))).scalar_one()


def _attempt_deadline(request: ServiceRequest, now: datetime) -> datetime | None:
    started, expires = request.attempt_started_at, request.attempt_expires_at
    if (
        request.attempt_id is not None and started is not None and expires is not None
        and started.tzinfo is not None and expires.tzinfo is not None
        and started <= now and timedelta(0) < expires - started <= _MAX_ATTEMPT_DURATION
    ):
        return expires
    return None


async def _record_failure(
    db: AsyncSession, request: ServiceRequest, *, code: str, stage: str, retryable: bool,
    paths: tuple[str, ...] = (),
) -> None:
    clear_validation(request)
    error = {"code": code, "stage": stage, "retryable": retryable}
    if paths:
        error["paths"] = list(paths)
    request.processing_error = error
    await record_status_transition(db, request, RequestStatus.PROCESSING_ERROR, code)


def _parse_field_sources(sources: object) -> dict[str, _FieldSource]:
    try:
        return _FIELD_SOURCES.validate_python(sources)
    except ValidationError as exc:
        location = exc.errors(include_input=False, include_context=False, include_url=False)[0]["loc"]
        path = location[0] if location and isinstance(location[0], str) else None
        raise InvalidFieldSource(path) from None


def validate_field_sources(sources: object, revision: int, nlp_result: NLPResult | None) -> None:
    """Check saved provenance before a current revision can be treated as validated."""
    for path, entry in _parse_field_sources(sources).items():
        valid_input_paths = {path, "execution_conditions"} if path in CONDITION_PATHS else {path}
        if (
            path not in _SOURCE_PATHS
            or (entry.input_path is not None and entry.input_path not in valid_input_paths)
            or (entry.revision is None and entry.source not in {"system", "legacy_unknown"})
            or (entry.revision is not None and entry.revision > revision)
            or (entry.original_value is not None and path != "service_type")
        ):
            raise InvalidFieldSource(path)
        if entry.source == "nlp" and (
            nlp_result is None or entry.revision != revision or entry.cleared is True
            or entry.evidence_path != path or path not in nlp_result.evidence
        ):
            raise InvalidFieldSource(path)


def _has_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_has_nul(key) or _has_nul(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_has_nul(item) for item in value)
    return False


def _validate_database_values(*values: Any) -> None:
    for value in values:
        if _has_nul(value):
            raise ProcessingResultInvalid
        try:
            json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            raise ProcessingResultInvalid from None


def request_readiness_values(request: ServiceRequest) -> dict[str, Any]:
    """Gather selected fields and revision without loading related ORM objects."""
    return {name: getattr(request, name) for name in (*_WRITABLE_FIELDS, *_COORDINATES, "revision", "raw_text")}


class RequestProcessingService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], *, nlp_timeout_seconds: float) -> None:
        if (
            isinstance(nlp_timeout_seconds, bool) or not isinstance(nlp_timeout_seconds, (int, float))
            or not 0 < nlp_timeout_seconds <= _MAX_NLP_TIMEOUT_SECONDS
        ):
            raise ValueError("invalid_nlp_timeout")
        self._sessions = sessions
        self._attempt_duration = timedelta(seconds=nlp_timeout_seconds) + _ATTEMPT_COMPLETION_MARGIN

    async def start_attempt(self, request_id: uuid.UUID) -> AttemptSnapshot:
        """Return a detached snapshot only after the new attempt has committed."""
        async with self._transaction() as db:
            request = await _lock_request(db, request_id)
            if request is None:
                raise ProcessingRequestNotFound
            if request.assigned_contractor_id is not None or (
                request.status not in _STARTABLE_STATUSES and request.status != RequestStatus.PARSING
            ):
                raise ProcessingAttemptConflict(AttemptConflictCode.NOT_PARSEABLE)
            if request.revision <= 0:
                raise ProcessingAttemptConflict(AttemptConflictCode.INVALID_METADATA)

            now = await _db_time(db)
            if request.status == RequestStatus.PARSING:
                deadline = _attempt_deadline(request, now)
                if deadline is None:
                    raise ProcessingAttemptConflict(AttemptConflictCode.INVALID_METADATA)
                if now < deadline:
                    raise ProcessingAttemptConflict(AttemptConflictCode.ACTIVE)
                await _record_failure(db, request, code="attempt_expired", stage="processing", retryable=True)
                await db.flush()
                now = await _db_time(db)
            elif any(value is not None for value in (
                request.attempt_id, request.attempt_started_at, request.attempt_expires_at,
            )):
                raise ProcessingAttemptConflict(AttemptConflictCode.INVALID_METADATA)

            clear_validation(request)
            key = AttemptKey(request_id, uuid.uuid4(), request.revision)
            expires_at = now + self._attempt_duration
            request.attempt_id = key.attempt_id
            request.attempt_started_at = now
            request.attempt_expires_at = expires_at
            await record_status_transition(db, request, RequestStatus.PARSING, "processing_started")
            snapshot = AttemptSnapshot(key, now, expires_at, request.raw_text)
        return snapshot

    async def verify_attempt(self, key: AttemptKey) -> None:
        """Check currentness under a row lock without writing a result."""
        async with self._current_attempt(key):
            pass

    async def finish_attempt(self, key: AttemptKey, nlp_result: NLPResult | None) -> ServiceRequestResponse:
        """Merge and save a checked extraction (or structured-only input) under the attempt lock."""
        async with self._current_attempt(key) as (db, request):
            try:
                if nlp_result is not None and nlp_result.fields.model_fields_set & {"vehicle_vin", "vehicle_license_plate"}:
                    raise ProcessingResultInvalid
                values = request_readiness_values(request)
                sources = request.field_sources if request.field_sources is not None else {}
                _parse_field_sources(sources)
                contradicted = contradicted_nlp_paths(nlp_result, request.raw_text) if nlp_result is not None else frozenset()
                merged = merge_request_fields(
                    values, sources, nlp_result, revision=key.revision, contradicted_nlp=contradicted,
                )
                if nlp_result is not None:
                    nlp_result = without_contradicted_facts(nlp_result, contradicted)
                if any(merged.values.get(name) != values[name] for name in _COORDINATES):
                    raise ProcessingResultInvalid
                validated_fields = ServiceRequestUpdate.model_validate({
                    name: merged.values.get(name) for name in (*_WRITABLE_FIELDS, *_COORDINATES)
                }, strict=True)
                updates = validated_fields.model_dump(mode="json", include=set(_WRITABLE_FIELDS), exclude_unset=True)
                selected = replace(merged, values={**merged.values, **updates})
                validate_field_sources(merged.field_sources, key.revision, nlp_result)
                readiness = validate_request_readiness(selected, revision=key.revision)
                if readiness.checked_revision != key.revision or (readiness.ready and readiness.missing_fields):
                    raise ProcessingResultInvalid
                stored = StoredParseResult.model_validate({
                    "storage_version": 1,
                    "nlp_result": nlp_result,
                    "readiness": {
                        "checked_revision": readiness.checked_revision,
                        "ready": readiness.ready,
                        "blocking_reasons": [{"code": reason.code, "paths": list(reason.paths)}
                                             for reason in readiness.blocking_reasons],
                    },
                }).model_dump(mode="json", exclude_unset=True)
                _validate_database_values(updates, merged.field_sources, merged.conflicts, readiness.missing_fields, stored)
            except (ValidationError, InvalidMergeNLPResult, NLPRevisionMismatch, ReadinessRevisionMismatch):
                raise ProcessingResultInvalid from None

            clear_validation(request)
            for name, value in updates.items():
                setattr(request, name, value)
            request.field_sources = merged.field_sources
            request.conflicts = merged.conflicts
            request.missing_fields = readiness.missing_fields
            request.validated_revision = readiness.checked_revision
            request.parsed_data = stored
            request.ai_confidence_score = nlp_result.ai_confidence_score if nlp_result is not None else None
            target, reason = (
                (RequestStatus.PARSED, "validation_passed") if readiness.ready else
                (RequestStatus.NEEDS_CLARIFICATION, "clarification_required")
            )
            await record_status_transition(db, request, target, reason)
            await db.flush()
            await db.refresh(request)
            try:
                response = ServiceRequestResponse.model_validate(request)
            except ValidationError:
                raise ProcessingResultInvalid from None
        return response

    async def fail_attempt(
        self, key: AttemptKey, failure: ProcessingFailure, *, paths: tuple[str, ...] = (),
    ) -> None:
        """Persist a technical failure for the current attempt before returning."""
        if not isinstance(failure, ProcessingFailure):
            raise ValueError("invalid_processing_failure")
        async with self._current_attempt(key) as (db, request):
            await _record_failure(
                db, request, code=failure.value,
                stage="validation" if failure is ProcessingFailure.VALIDATION_ERROR else "extraction",
                retryable=failure not in {ProcessingFailure.NLP_CONFIGURATION_ERROR, ProcessingFailure.VALIDATION_ERROR},
                paths=paths,
            )

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        try:
            async with self._sessions.begin() as db:
                yield db
        except (SQLAlchemyError, OSError, PostgresError, InterfaceError):
            raise ProcessingStorageUnavailable from None

    @asynccontextmanager
    async def _current_attempt(self, key: AttemptKey) -> AsyncIterator[tuple[AsyncSession, ServiceRequest]]:
        async with self._transaction() as db:
            request = await _lock_request(db, key.request_id)
            if (
                request is None or request.status != RequestStatus.PARSING or request.assigned_contractor_id is not None
                or request.attempt_id != key.attempt_id or type(key.revision) is not int
                or key.revision <= 0 or request.revision != key.revision
            ):
                raise ProcessingAttemptConflict(AttemptConflictCode.NOT_CURRENT)

            now = await _db_time(db)
            deadline = _attempt_deadline(request, now)
            if deadline is None or now >= deadline:
                raise ProcessingAttemptConflict(AttemptConflictCode.NOT_CURRENT)
            yield db, request
