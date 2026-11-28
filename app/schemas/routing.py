from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

from schemas.request import Latitude, Longitude


class RoutingInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RoutePoint(RoutingInput):
    latitude: Latitude
    longitude: Longitude


PositiveMeasure = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]


class TruckProfile(RoutingInput):
    height_m: PositiveMeasure
    width_m: PositiveMeasure
    length_m: PositiveMeasure
    weight_t: PositiveMeasure
    max_weight_t: PositiveMeasure | None = None
    axle_weight_t: PositiveMeasure | None = None

    @model_validator(mode="after")
    def check_weights(self) -> Self:
        if self.max_weight_t is not None and self.weight_t > self.max_weight_t:
            raise ValueError("Actual weight exceeds the authorized maximum")
        if self.axle_weight_t is not None and self.axle_weight_t > self.weight_t:
            raise ValueError("Axle load exceeds the actual vehicle weight")
        return self


class TowTruck(RoutingInput):
    position: RoutePoint | None = None
    empty_profile: TruckProfile | None = None
    loaded_profile: TruckProfile | None = None


class RoutingCandidate(RoutingInput):
    contractor_id: UUID
    truck_id: str | None = None
    truck: TowTruck


class RoutingRequest(RoutingInput):
    pickup: RoutePoint | None = None
    destination: RoutePoint | None = None
    truck: TowTruck = Field(default_factory=TowTruck)
    loading_duration_seconds: int = Field(default=0, strict=True, ge=0, le=86400)


class RouteStatus(StrEnum):
    OK = "ok"
    NEEDS_CLARIFICATION = "needs_clarification"
    NO_ROUTE = "no_route"
    PROVIDER_ERROR = "provider_error"


class RoutingFailure(StrEnum):
    NO_ROUTE = "no_route"
    NOT_CONFIGURED = "provider_not_configured"
    TIMEOUT = "provider_timeout"
    UNAVAILABLE = "provider_unavailable"
    AUTHENTICATION = "provider_authentication_failed"
    RATE_LIMIT = "provider_rate_limited"
    REQUEST_REJECTED = "provider_request_rejected"
    INVALID_RESPONSE = "invalid_provider_response"


class RouteEstimate(BaseModel):
    distance_meters: float = Field(ge=0, allow_inf_nan=False)
    duration_seconds: float = Field(ge=0, allow_inf_nan=False)
    traffic_type: Literal["realtime", "forecast", "disabled"] | None = None


class RouteLeg(RouteEstimate):
    profile: TruckProfile


class RoutePlan(BaseModel):
    status: RouteStatus
    provider: Literal["mock", "yandex"]
    approach: RouteLeg | None = None
    tow: RouteLeg | None = None
    missing_fields: tuple[str, ...] = ()
    failed_leg: Literal["approach", "tow"] | None = None
    reason: RoutingFailure | None = None


class CandidateRoutePlan(BaseModel):
    contractor_id: UUID
    truck_id: str | None = None
    plan: RoutePlan

    @computed_field
    @property
    def eta_to_pickup_seconds(self) -> float | None:
        if self.plan.status == RouteStatus.OK and self.plan.approach is not None:
            return self.plan.approach.duration_seconds
        return None
