from __future__ import annotations

from asyncio import timeout
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from math import asin, ceil, cos, radians, sin, sqrt
from typing import TYPE_CHECKING, Annotated, Literal, Protocol

import httpx
from pydantic import BaseModel, Field, SecretStr, ValidationError

from schemas.routing import (
    RouteEstimate, RouteLeg, RoutePlan, RoutePoint, RouteStatus,
    RoutingFailure, RoutingProvider, RoutingRequest, TowTruck, TruckProfile,
)

if TYPE_CHECKING:
    from config import Settings
    from services.request_dispatch import DispatchSnapshot

YANDEX_ROUTE_URL = "https://api.routing.yandex.net/v2/route"
OPENROUTESERVICE_ROUTE_URL = "https://api.heigit.org/openrouteservice/v2/directions/driving-hgv/json"


class RoutingError(Exception):
    def __init__(self, reason: RoutingFailure) -> None:
        self.reason = reason
        super().__init__(reason.value)


class Router(Protocol):
    @property
    def name(self) -> RoutingProvider: ...

    async def route(
        self, start: RoutePoint, end: RoutePoint, profile: TruckProfile, *,
        departure_at: datetime | None = None,
    ) -> RouteEstimate: ...


class RoutingService:
    def __init__(self, router: Router) -> None:
        self._router = router

    async def plan_for_dispatch(
        self, snapshot: DispatchSnapshot, truck: TowTruck, *, loading_duration_seconds: int = 0,
    ) -> RoutePlan:
        """Evaluate one candidate already checked for equipment and availability by Module 2."""
        return await self.plan(RoutingRequest(
            pickup=_stored_point(snapshot.location_lat, snapshot.location_lon),
            destination=_stored_point(snapshot.destination_lat, snapshot.destination_lon),
            truck=truck,
            loading_duration_seconds=loading_duration_seconds,
        ))

    async def plan(self, data: RoutingRequest) -> RoutePlan:
        position, empty, loaded = data.truck.position, data.truck.empty_profile, data.truck.loaded_profile
        missing = tuple(name for name, value in (
            ("pickup", data.pickup), ("destination", data.destination), ("truck.position", position),
            ("truck.empty_profile", empty), ("truck.loaded_profile", loaded),
        ) if value is None)
        if data.pickup is None or data.destination is None or position is None or empty is None or loaded is None:
            return RoutePlan(status=RouteStatus.NEEDS_CLARIFICATION, provider=self._router.name, missing_fields=missing)

        approach = None
        failed_leg: Literal["approach", "tow"] = "approach"
        started_at = datetime.now(UTC)
        try:
            estimate = await self._router.route(position, data.pickup, empty)
            approach = RouteLeg(**estimate.model_dump(), profile=empty)
            try:
                pickup_at = max(started_at + timedelta(seconds=approach.duration_seconds), datetime.now(UTC))
                departure = pickup_at + timedelta(seconds=data.loading_duration_seconds)
            except OverflowError:
                raise RoutingError(RoutingFailure.INVALID_RESPONSE) from None
            failed_leg = "tow"
            estimate = await self._router.route(data.pickup, data.destination, loaded, departure_at=departure)
        except RoutingError as exc:
            status = RouteStatus.NO_ROUTE if exc.reason is RoutingFailure.NO_ROUTE else RouteStatus.PROVIDER_ERROR
            return RoutePlan(
                status=status, provider=self._router.name, approach=approach, failed_leg=failed_leg, reason=exc.reason,
            )
        return RoutePlan(
            status=RouteStatus.OK, provider=self._router.name, approach=approach,
            tow=RouteLeg(**estimate.model_dump(), profile=loaded),
        )


def _stored_point(latitude: float | None, longitude: float | None) -> RoutePoint | None:
    try:
        return RoutePoint(latitude=latitude, longitude=longitude)
    except ValidationError:
        return None


class MockRouter:
    name: Literal["mock"] = "mock"

    async def route(
        self, start: RoutePoint, end: RoutePoint, profile: TruckProfile, *,
        departure_at: datetime | None = None,
    ) -> RouteEstimate:
        """Deterministic straight-line estimates for the offline demo."""
        lat1, lat2 = radians(start.latitude), radians(end.latitude)
        dlon = radians(end.longitude - start.longitude)
        fraction = sin((lat2 - lat1) / 2)**2 + cos(lat1) * cos(lat2) * sin(dlon / 2)**2
        distance = 2 * 6_371_000 * asin(sqrt(min(1, fraction)))
        return RouteEstimate(distance_meters=distance, duration_seconds=distance / (30_000 / 3600))


NonnegativeMeasure = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]


class _YandexStep(BaseModel):
    mode: Literal["truck"]
    length: NonnegativeMeasure
    duration: NonnegativeMeasure


class _YandexLeg(BaseModel):
    status: Literal["OK", "FAIL"]
    steps: list[_YandexStep] = Field(default_factory=list)


class _YandexRoute(BaseModel):
    legs: Annotated[list[_YandexLeg], Field(min_length=1, max_length=1)]


class _YandexResponse(BaseModel):
    route: _YandexRoute
    traffic_type: Literal["realtime", "forecast", "disabled"] | None = None


class YandexRouter:
    name: Literal["yandex"] = "yandex"

    def __init__(self, api_key: SecretStr, transport: httpx.AsyncBaseTransport, *, timeout_seconds: float) -> None:
        self._api_key = api_key
        self._transport = transport
        self._timeout_seconds = timeout_seconds

    async def route(
        self, start: RoutePoint, end: RoutePoint, profile: TruckProfile, *,
        departure_at: datetime | None = None,
    ) -> RouteEstimate:
        params = {
            "apikey": self._api_key.get_secret_value(),
            "waypoints": f"{start.latitude},{start.longitude}|{end.latitude},{end.longitude}",
            "mode": "truck",
            "weight": str(profile.weight_t),
            "height": str(profile.height_m),
            "width": str(profile.width_m),
            "length": str(profile.length_m),
        }
        if profile.max_weight_t is not None:
            params["max_weight"] = str(profile.max_weight_t)
        if profile.axle_weight_t is not None:
            params["axle_weight"] = str(profile.axle_weight_t)
        if departure_at is not None and departure_at > datetime.now(UTC):
            params["departure_time"] = str(ceil(departure_at.timestamp()))

        request = httpx.Request("GET", YANDEX_ROUTE_URL, params=params)
        try:
            # Use the transport directly: AsyncClient logs the full URL, including apikey.
            async with timeout(self._timeout_seconds):
                response = await self._transport.handle_async_request(request)
                try:
                    _check_status(response.status_code)
                    body = await response.aread()
                finally:
                    await response.aclose()
        except (TimeoutError, httpx.TimeoutException):
            raise RoutingError(RoutingFailure.TIMEOUT) from None
        except (httpx.TransportError, OSError):
            raise RoutingError(RoutingFailure.UNAVAILABLE) from None

        try:
            result = _YandexResponse.model_validate_json(body)
            leg = result.route.legs[0]
            if leg.status == "FAIL":
                raise RoutingError(RoutingFailure.NO_ROUTE)
            if not leg.steps:
                raise RoutingError(RoutingFailure.INVALID_RESPONSE)
            return RouteEstimate(
                distance_meters=sum(step.length for step in leg.steps),
                duration_seconds=sum(step.duration for step in leg.steps),
                traffic_type=result.traffic_type,
            )
        except ValidationError:
            raise RoutingError(RoutingFailure.INVALID_RESPONSE) from None


class _OpenRouteServiceSummary(BaseModel):
    distance: NonnegativeMeasure
    duration: NonnegativeMeasure


class _OpenRouteServiceRoute(BaseModel):
    summary: _OpenRouteServiceSummary


class _OpenRouteServiceQuery(BaseModel):
    profile: Literal["driving-hgv"]


class _OpenRouteServiceMetadata(BaseModel):
    query: _OpenRouteServiceQuery


class _OpenRouteServiceResponse(BaseModel):
    routes: Annotated[list[_OpenRouteServiceRoute], Field(min_length=1, max_length=1)]
    metadata: _OpenRouteServiceMetadata


class _OpenRouteServiceErrorDetail(BaseModel):
    code: int = Field(strict=True)


class _OpenRouteServiceErrorResponse(BaseModel):
    error: _OpenRouteServiceErrorDetail


class OpenRouteServiceRouter:
    name: Literal["openrouteservice"] = "openrouteservice"

    def __init__(self, api_key: SecretStr, transport: httpx.AsyncBaseTransport, *, timeout_seconds: float) -> None:
        self._api_key = api_key
        self._transport = transport
        self._timeout_seconds = timeout_seconds

    async def route(
        self, start: RoutePoint, end: RoutePoint, profile: TruckProfile, *,
        departure_at: datetime | None = None,
    ) -> RouteEstimate:
        restrictions = {
            "height": profile.height_m,
            "width": profile.width_m,
            "length": profile.length_m,
            "weight": profile.weight_t,
        }
        if profile.axle_weight_t is not None:
            restrictions["axleload"] = profile.axle_weight_t
        request = httpx.Request(
            "POST", OPENROUTESERVICE_ROUTE_URL,
            headers={"Authorization": self._api_key.get_secret_value()},
            json={
                "coordinates": [[start.longitude, start.latitude], [end.longitude, end.latitude]],
                "units": "m",
                "instructions": False,
                "geometry": False,
                "options": {"vehicle_type": "hgv", "profile_params": {"restrictions": restrictions}},
            },
        )
        try:
            async with timeout(self._timeout_seconds):
                response = await self._transport.handle_async_request(request)
                try:
                    if response.status_code == 404:
                        _check_openrouteservice_not_found(await response.aread())
                    _check_status(response.status_code)
                    body = await response.aread()
                finally:
                    await response.aclose()
        except (TimeoutError, httpx.TimeoutException):
            raise RoutingError(RoutingFailure.TIMEOUT) from None
        except (httpx.TransportError, OSError):
            raise RoutingError(RoutingFailure.UNAVAILABLE) from None

        try:
            summary = _OpenRouteServiceResponse.model_validate_json(body).routes[0].summary
        except ValidationError:
            raise RoutingError(RoutingFailure.INVALID_RESPONSE) from None
        return RouteEstimate(distance_meters=summary.distance, duration_seconds=summary.duration)


def _check_openrouteservice_not_found(body: bytes) -> None:
    try:
        code = _OpenRouteServiceErrorResponse.model_validate_json(body).error.code
    except ValidationError:
        return
    # ORS uses separate codes for a missing route and an unsnappable waypoint.
    if code in (2009, 2010):
        raise RoutingError(RoutingFailure.NO_ROUTE)


def _check_status(code: int) -> None:
    if code == 200:
        return
    if code in (401, 403):
        raise RoutingError(RoutingFailure.AUTHENTICATION)
    if code == 429:
        raise RoutingError(RoutingFailure.RATE_LIMIT)
    if 400 <= code < 500:
        raise RoutingError(RoutingFailure.REQUEST_REJECTED)
    raise RoutingError(RoutingFailure.UNAVAILABLE)


@asynccontextmanager
async def create_routing_service(
    provider: RoutingProvider, api_key: SecretStr | None = None, *, timeout_seconds: float = 5,
) -> AsyncIterator[RoutingService]:
    if provider == "mock":
        yield RoutingService(MockRouter())
        return
    if api_key is None or not api_key.get_secret_value().strip():
        raise RoutingError(RoutingFailure.NOT_CONFIGURED)
    async with httpx.AsyncHTTPTransport() as transport:
        router_type = OpenRouteServiceRouter if provider == "openrouteservice" else YandexRouter
        yield RoutingService(router_type(api_key, transport, timeout_seconds=timeout_seconds))


def create_configured_routing_service(settings: Settings) -> AbstractAsyncContextManager[RoutingService]:
    if settings.ROUTING_PROVIDER == "openrouteservice":
        return create_routing_service(
            settings.ROUTING_PROVIDER, settings.OPENROUTESERVICE_API_KEY,
            timeout_seconds=settings.OPENROUTESERVICE_TIMEOUT_SECONDS,
        )
    return create_routing_service(
        settings.ROUTING_PROVIDER, settings.YANDEX_ROUTER_API_KEY,
        timeout_seconds=settings.YANDEX_ROUTER_TIMEOUT_SECONDS,
    )
