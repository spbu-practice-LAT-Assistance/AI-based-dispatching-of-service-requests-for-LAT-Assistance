from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from config import Settings
from models.contractor import Contractor
from models.request import RequestStatus
from schemas.contractor_rating import RankingDiagnostics, RatingCandidate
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
        diagnostics = RankingDiagnostics(missing_contractor_record=len(incoming))
        async with self.sessions() as db:
            if incoming:
                records = await db.scalars(select(Contractor).where(Contractor.id.in_(incoming)))
                for record in records:
                    diagnostics.missing_contractor_record -= 1
                    if record.latitude is None or record.longitude is None:
                        diagnostics.missing_contractor_coordinates += 1
                        continue
                    position = RoutePoint.from_stored(record.latitude, record.longitude)
                    if position is None:
                        diagnostics.invalid_contractor_coordinates += 1
                        continue
                    if record.empty_profile is None or record.loaded_profile is None:
                        diagnostics.missing_contractor_profile += 1
                        continue
                    try:
                        truck = TowTruck(
                            position=position,
                            empty_profile=TruckProfile.model_validate(record.empty_profile),
                            loaded_profile=TruckProfile.model_validate(record.loaded_profile),
                        )
                    except ValidationError:
                        diagnostics.invalid_contractor_profile += 1
                        continue
                    tariff = incoming[record.id]
                    candidates.append(RatingCandidate(
                        contractor_id=record.id, truck=truck,
                        base_price=tariff.base_price, price_per_minute=tariff.price_per_minute,
                    ))

        async with self.sessions() as db:
            service = ContractorRatingService(db)
            if not candidates:
                return RankingResponse(rules_version=service.policy.rules_version, diagnostics=diagnostics)
            try:
                async with create_configured_routing_service(self.settings) as routing:
                    service.routing = routing
                    result = await service.rank(snapshot, candidates)
            except RoutingError as exc:
                diagnostics.route_status = RouteStatus.PROVIDER_ERROR
                diagnostics.provider_failure_code = exc.reason
                raise RankingServiceError(exc.reason.value, diagnostics=diagnostics) from None

        if result.diagnostics is not None:
            diagnostics.route_status = result.diagnostics.route_status
            diagnostics.routing_failures = result.diagnostics.routing_failures
            diagnostics.provider_failure_code = result.diagnostics.provider_failure_code
            diagnostics.missing_request_geometry = result.diagnostics.missing_request_geometry
            diagnostics.unrepresentable_estimated_price = result.diagnostics.unrepresentable_estimated_price
            diagnostics.missing_contractor_profile += result.diagnostics.missing_contractor_profile
        if result.status == RouteStatus.PROVIDER_ERROR:
            raise RankingServiceError(result.reason or result.status.value, diagnostics=diagnostics)
        return RankingResponse(
            rules_version=result.rules_version,
            diagnostics=diagnostics,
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

