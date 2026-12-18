from __future__ import annotations

import math
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from config import settings
from models.contractor import Contractor
from schemas.selection_contracts import RankingCandidateInput, RankingRequest
from services.request_dispatch import DispatchSnapshot

EARTH_RADIUS_KM = 6371.0088

CITY_ALIASES: dict[str, tuple[str, ...]] = {
    "санкт-петербург": ("санкт-петербург", "спб", "петербург"),
    "москва": ("москва", "мск"),
}

EQUIPMENT_VEHICLE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "wheel_dollies": ("подкатные тележки", "wheel_dollies"),
    "crane_manipulator": ("манипулятор", "кран"),
    "manipulator": ("манипулятор", "кран"),
    "flatbed": ("сдвижн", "платформ"),
    "partial_lift": ("частичн", "брил"),
    "low_clearance": ("подземн", "низкорамн", "габарит"),
    "heavy_duty": ("грузов", "тяжел"),
}


@dataclass(frozen=True)
class CandidateSelectionResult:
    """Результат жёсткой фильтрации и предвыборки топ-N кандидатов."""

    candidates: list[RankingCandidateInput]
    contractors_by_id: dict[str, Contractor]
    total_available_checked: int
    rejected_counts: dict[str, int] = field(default_factory=dict)


def _normalize_text(value: str) -> str:
    return value.strip().lower().replace("ё", "е")


def _contractor_rating_score(contractor: Contractor) -> float | None:
    if contractor.rating is None:
        return None
    return contractor.rating.score


def _contractor_service_price(
    contractor: Contractor,
    service_type: str | None,
) -> tuple[float | None, float | None]:
    if not service_type:
        return None, None
    target = _normalize_text(service_type)
    prices = getattr(contractor, "service_prices", None) or []
    for price in prices:
        if _normalize_text(price.service_type) == target:
            return float(price.base_price), float(price.price_per_minute)
    return None, None


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Расстояние по прямой (формула гаверсинуса) в километрах."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return round(EARTH_RADIUS_KM * c, 3)


def _matches_service_type(contractor: Contractor, service_type: str) -> bool:
    target = _normalize_text(service_type)
    return any(_normalize_text(item) == target for item in (contractor.service_types or []))


def _matches_city(contractor: Contractor, city: str) -> bool:
    normalized_city = _normalize_text(city)
    if not normalized_city:
        return True

    tokens = CITY_ALIASES.get(normalized_city, (normalized_city,))
    areas = [_normalize_text(area) for area in (contractor.service_area or [])]
    return any(token in area for area in areas for token in tokens)


def _matches_category(contractor: Contractor, category: str) -> bool:
    """Специализации из каталога для категорий, предлагаемых клиентским ботом."""
    category = _normalize_text(category)
    services = {_normalize_text(s) for s in contractor.service_types or []}
    if category in {"light_commercial", "лкт", "легкий коммерческий автомобиль"}:
        return bool(services & {"lcv_cmf_towing", "lcv_box_towing"})
    if category in {"truck", "грузовой автомобиль", "грузовик"}:
        return "truck_towing" in services or _matches_equipment(contractor, ("heavy_duty",))
    # Обычная эвакуация уже проверена через service_types.
    return True


def _matches_equipment(
    contractor: Contractor,
    equipment_requirements: tuple[str, ...] | None,
) -> bool:
    if not equipment_requirements:
        return True

    vehicle_text = " ".join(_normalize_text(v) for v in (contractor.vehicle_types or []))
    if not vehicle_text:
        return False

    for requirement in equipment_requirements:
        req_norm = _normalize_text(requirement)
        keywords = EQUIPMENT_VEHICLE_KEYWORDS.get(req_norm, (req_norm,))
        if not any(keyword in vehicle_text for keyword in keywords):
            return False
    return True


def _to_ranking_input(
    contractor: Contractor,
    distance_km: float | None,
    service_type: str | None = None,
) -> RankingCandidateInput:
    base_price, price_per_minute = _contractor_service_price(contractor, service_type)
    return RankingCandidateInput(
        contractor_id=contractor.id,
        company_name=contractor.name,
        service_types=list(contractor.service_types or []),
        service_area=list(contractor.service_area or []),
        vehicle_types=list(contractor.vehicle_types or []),
        rating=_contractor_rating_score(contractor),
        avg_response_minutes=contractor.avg_response_minutes,
        active_requests_count=contractor.active_requests_count,
        max_concurrent_requests=contractor.max_concurrent_requests,
        location_lat=contractor.latitude,
        location_lon=contractor.longitude,
        straight_line_distance_km=distance_km,
        base_price=base_price,
        price_per_minute=price_per_minute,
    )


async def select_candidates(
    db: AsyncSession,
    snapshot: DispatchSnapshot,
    *,
    limit: int | None = None,
    exclude_contractor_ids: set[str] | None = None,
) -> CandidateSelectionResult:
    """Отбирает доступных исполнителей по жёстким фильтрам и возвращает топ-N ближайших."""
    effective_limit = limit if limit is not None else settings.SELECTION_CANDIDATES_LIMIT
    excluded = exclude_contractor_ids or set()

    stmt = (
        select(Contractor)
        .options(
            selectinload(Contractor.rating),
            selectinload(Contractor.service_prices),
        )
        .where(
            Contractor.is_active.is_(True),
            Contractor.is_available.is_(True),
            Contractor.active_requests_count < Contractor.max_concurrent_requests,
        )
    )
    available_contractors = list((await db.scalars(stmt)).all())

    rejected_counts: dict[str, int] = {
        "excluded": 0,
        "service_type": 0,
        "service_area": 0,
        "vehicle_category": 0,
        "equipment": 0,
    }

    has_request_coords = snapshot.location_lat is not None and snapshot.location_lon is not None
    equipment = snapshot.equipment_requirements or ()
    if snapshot.execution_conditions.wheels_locked and "wheel_dollies" not in equipment:
        equipment = (*equipment, "wheel_dollies")
    eligible: list[tuple[Contractor, float | None]] = []

    for contractor in available_contractors:
        if contractor.id in excluded:
            rejected_counts["excluded"] += 1
            continue
        if not _matches_service_type(contractor, snapshot.service_type):
            rejected_counts["service_type"] += 1
            continue
        if not _matches_city(contractor, snapshot.city):
            rejected_counts["service_area"] += 1
            continue
        if not _matches_category(contractor, snapshot.vehicle_category):
            rejected_counts["vehicle_category"] += 1
            continue
        if not _matches_equipment(contractor, equipment):
            rejected_counts["equipment"] += 1
            continue

        distance_km: float | None = None
        if (
            has_request_coords
            and contractor.latitude is not None
            and contractor.longitude is not None
        ):
            distance_km = haversine_km(
                snapshot.location_lat,
                snapshot.location_lon,
                contractor.latitude,
                contractor.longitude,
            )

        eligible.append((contractor, distance_km))

    if has_request_coords:
        eligible.sort(
            key=lambda item: (
                item[1] is None,
                item[1] if item[1] is not None else float("inf"),
                -(_contractor_rating_score(item[0]) if _contractor_rating_score(item[0]) is not None else -1.0),
                item[0].avg_response_minutes if item[0].avg_response_minutes is not None else 10_000,
                str(item[0].id),
            )
        )
    else:
        eligible.sort(
            key=lambda item: (
                -(_contractor_rating_score(item[0]) if _contractor_rating_score(item[0]) is not None else -1.0),
                item[0].avg_response_minutes if item[0].avg_response_minutes is not None else 10_000,
                item[0].active_requests_count / max(item[0].max_concurrent_requests, 1),
                str(item[0].id),
            )
        )

    top_items = eligible[:effective_limit]
    candidates = [
        _to_ranking_input(contractor, dist, snapshot.service_type)
        for contractor, dist in top_items
    ]
    contractors_by_id = {contractor.id: contractor for contractor, _ in top_items}

    return CandidateSelectionResult(
        candidates=candidates,
        contractors_by_id=contractors_by_id,
        total_available_checked=len(available_contractors),
        rejected_counts=rejected_counts,
    )


def build_ranking_request(
    snapshot: DispatchSnapshot,
    candidates: list[RankingCandidateInput],
) -> RankingRequest:
    """Собирает запрос на ранжирование для модуля 3 из снимка заявки и топ-N кандидатов."""
    return RankingRequest(
        request_id=snapshot.id,
        request_revision=snapshot.revision,
        service_type=snapshot.service_type,
        city=snapshot.city,
        location_address=snapshot.location_address,
        destination_address=snapshot.destination_address,
        location_lat=snapshot.location_lat,
        location_lon=snapshot.location_lon,
        destination_lat=snapshot.destination_lat,
        destination_lon=snapshot.destination_lon,
        vehicle_category=snapshot.vehicle_category,
        wheels_locked=snapshot.execution_conditions.wheels_locked,
        access_restricted=snapshot.execution_conditions.access_restricted,
        equipment_requirements=(
            list(snapshot.equipment_requirements)
            if snapshot.equipment_requirements is not None
            else None
        ),
        candidates=candidates,
    )
