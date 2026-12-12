from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field

from schemas.routing import RouteStatus, TowTruck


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


class RatingResult(BaseModel):
    status: RouteStatus
    missing_fields: tuple[str, ...] = ()
    reason: str | None = None
    rules_version: str
    ranked_candidates: list[RankedCandidate] = Field(default_factory=list)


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
