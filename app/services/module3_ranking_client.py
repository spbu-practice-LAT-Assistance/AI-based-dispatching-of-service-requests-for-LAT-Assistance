from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from config import Settings
from models.contractor import Contractor
from models.request import RequestStatus
from schemas.contractor_rating import RatingCandidate
from schemas.routing import RoutePoint, RouteStatus, TowTruck, TruckProfile
from schemas.selection_contracts import RankedCandidate, RankingRequest, RankingResponse
from services.contractor_rating import ContractorRatingService
from services.request_dispatch import DispatchConditions, DispatchSnapshot
from services.routing import RoutingError, create_configured_routing_service
from services.selection_contracts import RankingServiceError


class Module3RankingClient:
    def __init__(self, settings: Settings, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.settings = settings
        self.sessions = sessions

    async def rank_candidates(self, payload: RankingRequest) -> RankingResponse:
        snapshot = DispatchSnapshot(
            id=payload.request_id,
            revision=payload.request_revision,
            validated_revision=payload.request_revision,
            status=RequestStatus.DISPATCHING,
            service_type=payload.service_type,
            city=payload.city,
            location_address=payload.location_address,
            destination_address=payload.destination_address,
            vehicle_category=payload.vehicle_category,
            execution_conditions=DispatchConditions(payload.wheels_locked, payload.access_restricted, None),
            equipment_requirements=tuple(payload.equipment_requirements) if payload.equipment_requirements is not None else None,
            location_lat=payload.location_lat,
            location_lon=payload.location_lon,
            destination_lat=payload.destination_lat,
            destination_lon=payload.destination_lon,
        )
        incoming = {candidate.contractor_id: candidate for candidate in payload.candidates}
        candidates = []
        async with self.sessions() as db:
            if incoming:
                records = await db.scalars(select(Contractor).where(Contractor.id.in_(incoming)))
                for record in records:
                    candidate = incoming[record.id]
                    lat, lon = candidate.location_lat, candidate.location_lon
                    if lat is None or lon is None:
                        lat, lon = record.latitude, record.longitude
                    try:
                        truck = TowTruck(
                            position=RoutePoint(latitude=lat, longitude=lon),
                            empty_profile=TruckProfile.model_validate(record.empty_profile),
                            loaded_profile=TruckProfile.model_validate(record.loaded_profile),
                        )
                    except ValidationError:
                        continue
                    candidates.append(RatingCandidate(
                        contractor_id=record.id,
                        truck=truck,
                        base_price=candidate.base_price,
                        price_per_minute=candidate.price_per_minute,
                    ))

        async with self.sessions() as db:
            service = ContractorRatingService(db)
            if not candidates:
                return RankingResponse(rules_version=service.policy.rules_version)
            try:
                async with create_configured_routing_service(self.settings) as routing:
                    service.routing = routing
                    result = await service.rank(snapshot, candidates)
            except RoutingError as exc:
                raise RankingServiceError(exc.reason.value) from exc

        if result.status == RouteStatus.PROVIDER_ERROR:
            raise RankingServiceError(result.reason or result.status.value)
        return RankingResponse(
            rules_version=result.rules_version,
            no_route=result.status == RouteStatus.NO_ROUTE,
            candidates=[
                RankedCandidate(
                    contractor_id=item.contractor_id,
                    truck_id=item.truck_id,
                    rank=item.rank,
                    score=item.score,
                    eta_to_pickup_seconds=item.eta_to_pickup_seconds,
                    distance_km=incoming[item.contractor_id].straight_line_distance_km,
                    base_price=incoming[item.contractor_id].base_price,
                    price_per_minute=incoming[item.contractor_id].price_per_minute,
                    estimated_price=item.estimated_price,
                )
                for item in result.ranked_candidates
            ],
        )

