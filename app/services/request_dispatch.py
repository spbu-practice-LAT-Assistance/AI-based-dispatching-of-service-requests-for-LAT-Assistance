"""Admission to dispatch for one committed, checked request revision."""

import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

from asyncpg import InterfaceError, PostgresError
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import exists, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from config import Settings, settings
from models.dispatch_operation import DispatchOperation
from models.request import RequestStatus, ServiceRequest
from schemas.nlp import CONDITION_PATHS
from schemas.parse_storage import StoredParseResult
from schemas.request import ServiceRequestUpdate
from schemas.routing import RoutePoint
from services.clarification import has_unresolved_escalation
from services.dispatch_operations import has_dispatch_records, lock_request, log_transition, new_operation
from services.request_history import record_status_transition
from services.request_merge import NONBLOCKING_CONFLICT_FIELDS, MergeConflict, MergeDiagnostics, MergeResult
from services.request_normalization import normalize_nlp_fields, normalize_request_fields
from services.request_processing import ProcessingResultInvalid, request_readiness_values, validate_field_sources
from services.request_validation import ReadinessRevisionMismatch, validate_request_readiness


_HANDED_OFF_STATUSES = frozenset({
    RequestStatus.DISPATCHING, RequestStatus.ASSIGNED, RequestStatus.IN_PROGRESS,
    RequestStatus.COMPLETED, RequestStatus.ESCALATED,
})
_CONFLICTS = TypeAdapter(list[MergeConflict])
# The supplementary check evaluates only the saved facts. The stored readiness
# decision, including its rejected-fact blockers, is mandatory in its own right.
_SELECTED_FIELDS_ONLY = MergeDiagnostics(
    removed_nlp_paths=(), rejected_nlp_paths=(), legacy_unknown_paths=(),
    existing_unmapped_paths=(), existing_unsupported_paths=(), nlp_unmapped_paths=(), nlp_unsupported_paths=(),
)


class DispatchCode(StrEnum):
    NOT_FOUND = "request_not_found"
    NOT_READY = "request_not_ready"
    ROUTE_GEOMETRY_REQUIRED = "route_geometry_required"
    ALREADY_STARTED = "dispatch_already_started"
    CLARIFICATION_UNRESOLVED = "clarification_escalation_unresolved"
    STORAGE_UNAVAILABLE = "storage_unavailable"


class DispatchError(Exception):
    def __init__(self, code: DispatchCode, *, paths: tuple[str, ...] = ()) -> None:
        self.code = code
        self.paths = paths
        super().__init__(code.value)


@dataclass(frozen=True)
class DispatchConditions:
    wheels_locked: bool
    access_restricted: bool
    details: str | None = field(repr=False)


@dataclass(frozen=True)
class DispatchSnapshot:
    id: uuid.UUID
    revision: int
    validated_revision: int
    status: Literal[RequestStatus.DISPATCHING]
    service_type: str
    city: str
    location_address: str = field(repr=False)
    destination_address: str = field(repr=False)
    vehicle_category: str
    execution_conditions: DispatchConditions
    equipment_requirements: tuple[str, ...] | None
    location_lat: float | None = field(default=None, repr=False)
    location_lon: float | None = field(default=None, repr=False)
    destination_lat: float | None = field(default=None, repr=False)
    destination_lon: float | None = field(default=None, repr=False)


def dispatch_already_started(request: ServiceRequest) -> bool:
    return request.status in _HANDED_OFF_STATUSES or request.assigned_contractor_id is not None


def check_dispatch_readiness(request: ServiceRequest, *, claimed: bool = False) -> None:
    """Check an internal saved card without writing it or acquiring dispatch rights."""
    if not claimed and dispatch_already_started(request):
        raise DispatchError(DispatchCode.ALREADY_STARTED)
    expected_status = RequestStatus.DISPATCHING if claimed else RequestStatus.PARSED
    if (
        request.status != expected_status or request.assigned_contractor_id is not None
        or type(request.revision) is not int or request.revision <= 0
        or type(request.validated_revision) is not int or request.validated_revision != request.revision
        or request.service_type != "towing" or request.missing_fields != []
        or request.processing_error is not None
        or any(value is not None for value in (request.attempt_id, request.attempt_started_at, request.attempt_expires_at))
    ):
        raise DispatchError(DispatchCode.NOT_READY)

    revision = request.revision
    values = request_readiness_values(request)
    try:
        stored = StoredParseResult.model_validate(request.parsed_data)
        if stored.readiness.checked_revision != revision or not stored.readiness.ready or stored.readiness.blocking_reasons:
            raise DispatchError(DispatchCode.NOT_READY)
        conflicts = _CONFLICTS.validate_python(request.conflicts, strict=True)
        if any(
            item["blocking"] or item["field"] not in NONBLOCKING_CONFLICT_FIELDS or item["alternative_source"] != "nlp"
            or item["selected_source"] not in {"structured", "operator_confirmed", "system", "legacy_unknown"}
            for item in conflicts
        ):
            raise DispatchError(DispatchCode.NOT_READY)

        ServiceRequestUpdate.model_validate({name: value for name, value in values.items() if name != "revision"}, strict=True)
        validate_field_sources(request.field_sources, revision, stored.nlp_result)
        if request.field_sources.get("service_type", {}).get("original_value") is not None:
            raise DispatchError(DispatchCode.NOT_READY)
        if stored.nlp_result is not None:
            extracted = normalize_nlp_fields(stored.nlp_result).values
            if "vehicle_model" in extracted:
                extracted["vehicle_model"] = normalize_request_fields({
                    "vehicle_brand": values["vehicle_brand"], "vehicle_model": stored.nlp_result.fields.vehicle_model,
                }).values["vehicle_model"]
            for path, source in request.field_sources.items():
                if source["source"] != "nlp":
                    continue
                if path in CONDITION_PATHS:
                    name = path.rsplit(".", 1)[1]
                    selected = (values["execution_conditions"] or {}).get(name)
                    candidate = extracted["execution_conditions"][name]
                else:
                    selected, candidate = values[path], extracted[path]
                if selected != candidate:
                    raise DispatchError(DispatchCode.NOT_READY)
        readiness = validate_request_readiness(MergeResult(
            values=values, field_sources=request.field_sources, conflicts=conflicts,
            diagnostics=_SELECTED_FIELDS_ONLY, input_revision=revision,
        ), revision=revision)
    except (ValidationError, ProcessingResultInvalid, ReadinessRevisionMismatch):
        raise DispatchError(DispatchCode.NOT_READY) from None
    if not readiness.ready:
        raise DispatchError(DispatchCode.NOT_READY)


def build_dispatch_snapshot(request: ServiceRequest) -> DispatchSnapshot:
    conditions = request.execution_conditions
    equipment = request.equipment_requirements
    return DispatchSnapshot(
        id=request.id, revision=request.revision, validated_revision=request.validated_revision,
        status=RequestStatus.DISPATCHING, service_type="towing", city=request.city,
        location_address=request.location_address, destination_address=request.destination_address,
        vehicle_category=request.vehicle_category, execution_conditions=DispatchConditions(
            wheels_locked=conditions["wheels_locked"], access_restricted=conditions["access_restricted"],
            details=conditions.get("details"),
        ), equipment_requirements=tuple(equipment) if equipment is not None else None,
        location_lat=request.location_lat, location_lon=request.location_lon,
        destination_lat=request.destination_lat, destination_lon=request.destination_lon,
    )


def check_route_readiness(snapshot: DispatchSnapshot) -> None:
    """Check both persisted points required by the supported towing workflow."""
    paths = []
    if RoutePoint.from_stored(snapshot.location_lat, snapshot.location_lon) is None:
        paths.extend(("location_lat", "location_lon"))
    if RoutePoint.from_stored(snapshot.destination_lat, snapshot.destination_lon) is None:
        paths.extend(("destination_lat", "destination_lon"))
    if paths:
        raise DispatchError(DispatchCode.ROUTE_GEOMETRY_REQUIRED, paths=tuple(paths))


class RequestDispatchService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], app_settings: Settings = settings) -> None:
        self._sessions = sessions
        self._settings = app_settings

    async def claim_dispatch(self, request_id: uuid.UUID, *, owner_token: uuid.UUID | None = None) -> DispatchSnapshot:
        """Атомарно фиксирует операцию, переход в dispatching и историю заявки."""
        try:
            async with self._sessions.begin() as db:
                request = await lock_request(db, request_id)
                if request is None:
                    raise DispatchError(DispatchCode.NOT_FOUND)
                check_dispatch_readiness(request)
                if await has_dispatch_records(db, request_id) or await db.scalar(select(
                    exists().where(DispatchOperation.request_id == request_id),
                )):
                    raise DispatchError(DispatchCode.ALREADY_STARTED)
                if await has_unresolved_escalation(db, request_id):
                    raise DispatchError(DispatchCode.CLARIFICATION_UNRESOLVED)
                snapshot = build_dispatch_snapshot(request)
                check_route_readiness(snapshot)
                started_at, now = (await db.execute(select(func.transaction_timestamp(), func.clock_timestamp()))).one()
                if (now - started_at).total_seconds() >= self._settings.dispatch_budget_seconds:
                    raise DispatchError(DispatchCode.STORAGE_UNAVAILABLE)
                operation = new_operation(request, owner_token or uuid.uuid4(), started_at, now, self._settings)
                db.add(operation)
                await record_status_transition(db, request, RequestStatus.DISPATCHING, "dispatch_started")
                await db.flush()
                log_transition(operation, "claim")
        except (SQLAlchemyError, OSError, PostgresError, InterfaceError):
            raise DispatchError(DispatchCode.STORAGE_UNAVAILABLE) from None
        return snapshot
