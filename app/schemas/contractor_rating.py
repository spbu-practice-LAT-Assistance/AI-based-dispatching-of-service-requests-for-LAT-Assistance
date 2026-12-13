from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt

from schemas.routing import RouteStatus, RoutingFailure, TowTruck


class ContractorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str
    is_active: bool
    latitude: float | None
    longitude: float | None


class RatingCandidate(BaseModel):
    contractor_id: str
    truck_id: str | None = None
    truck: TowTruck
    base_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    price_per_minute: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class RankedCandidate(BaseModel):
    contractor_id: str
    truck_id: str | None = None
    rank: int
    score: float
    eta_to_pickup_seconds: float
    estimated_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class RankingDiagnostics(BaseModel):
    """Fixed codes and counts at the current ranking and routing boundaries."""

    route_status: RouteStatus | None = None
    routing_failures: dict[Literal["approach", "tow"], dict[RoutingFailure, NonNegativeInt]] = Field(
        default_factory=dict,
    )
    provider_failure_code: RoutingFailure | None = None
    missing_request_geometry: NonNegativeInt = 0
    unrepresentable_estimated_price: NonNegativeInt = 0
    missing_contractor_record: NonNegativeInt = 0
    missing_contractor_coordinates: NonNegativeInt = 0
    invalid_contractor_coordinates: NonNegativeInt = 0
    missing_contractor_profile: NonNegativeInt = 0
    invalid_contractor_profile: NonNegativeInt = 0


class RatingResult(BaseModel):
    status: RouteStatus
    missing_fields: tuple[str, ...] = ()
    reason: str | None = None
    rules_version: str
    ranked_candidates: list[RankedCandidate] = Field(default_factory=list)
    diagnostics: RankingDiagnostics | None = None


class ClosedOrderIn(BaseModel):
    contractor_id: str
    order_id: str
    response_minutes: float | None = Field(default=None, ge=0)
    deadline_met: bool | None = None
    successful: bool | None = None
    offered_at: datetime | None = None
    accepted_at: datetime | None = None
    completed_at: datetime | None = None
    cancelled: bool = False
    excluded: bool = False
    cancellation_reason: str | None = None
