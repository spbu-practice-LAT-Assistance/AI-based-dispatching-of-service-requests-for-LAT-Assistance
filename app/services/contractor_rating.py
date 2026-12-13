from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.contractor import Contractor, ContractorOrder, ContractorRating
from schemas.contractor_rating import RankedCandidate, RankingDiagnostics, RatingCandidate, RatingResult
from schemas.routing import RoutePlan, RouteStatus, RoutingFailure
from services.request_dispatch import DispatchSnapshot
from services.routing import RoutingService


@dataclass(frozen=True)
class RatingPolicy:
    neutral_score: float = 50.0
    response_target_minutes: float = 30.0
    min_evidence_orders: int = 2
    response_weight: float = 1.0
    deadline_weight: float = 1.0
    outcome_weight: float = 1.0
    max_proximity_bonus: float = 20.0
    # Version exposed by transient ranking; historical ratings are unversioned.
    rules_version: str = "rating-v2"
    max_price_bonus: float = 20.0


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def calculate_historical_score(orders: list[ContractorOrder], policy: RatingPolicy) -> dict[str, Any]:
    """Рассчитывает только историческую составляющую, без географического бонуса"""
    usable = [o for o in orders if not o.excluded and not o.cancelled]
    response_values: list[float] = []
    deadline_values: list[float] = []
    outcome_values: list[float] = []
    evidence_ids: set[str] = set()

    for order in usable:
        response = order.response_minutes
        if response is None and order.offered_at and order.accepted_at:
            start = order.offered_at
            accepted = order.accepted_at
            if start.tzinfo is None:
                start = start.replace(tzinfo=UTC)
            if accepted.tzinfo is None:
                accepted = accepted.replace(tzinfo=UTC)
            response = (accepted - start).total_seconds() / 60

        if response is not None and response >= 0 and policy.response_target_minutes > 0:
            response_values.append(max(0.0, min(100.0, 100.0 * (1 - response / policy.response_target_minutes))))
            evidence_ids.add(order.order_id)
        if order.deadline_met is not None:
            deadline_values.append(100.0 if order.deadline_met else 0.0)
            evidence_ids.add(order.order_id)
        if order.successful is not None:
            outcome_values.append(100.0 if order.successful else 0.0)
            evidence_ids.add(order.order_id)

    response_score = _mean(response_values)
    deadline_score = _mean(deadline_values)
    outcome_score = _mean(outcome_values)

    if len(evidence_ids) < policy.min_evidence_orders:
        score, neutral = policy.neutral_score, True
        note = "Недостаточно подтверждённых заказов; сохранена нейтральная оценка"
    else:
        metrics = [
            (response_score, policy.response_weight),
            (deadline_score, policy.deadline_weight),
            (outcome_score, policy.outcome_weight),
        ]
        metrics = [(v, w) for v, w in metrics if v is not None and w > 0]
        total_weight = sum(w for _, w in metrics)
        score = sum(v * w for v, w in metrics) / total_weight if total_weight else policy.neutral_score
        neutral = False
        note = "Исторический рейтинг рассчитан по доступным показателям"

    return {
        "score": round(score, 2), "is_neutral": neutral,
        "total_orders": len(usable), "evidence_orders": len(evidence_ids),
        "response_score": round(response_score, 2) if response_score is not None else None,
        "deadline_score": round(deadline_score, 2) if deadline_score is not None else None,
        "outcome_score": round(outcome_score, 2) if outcome_score is not None else None,
        "note": note,
    }


def proximity_bonus(duration_seconds: float, fastest_seconds: float, slowest_seconds: float, max_bonus: float = 20.0) -> float:
    """Быстрейший кандидат получает max_bonus, самый медленный — 0"""
    if max_bonus < 0:
        raise ValueError("max_bonus не может быть отрицательным")
    if slowest_seconds <= fastest_seconds:
        return max_bonus
    ratio = (slowest_seconds - duration_seconds) / (slowest_seconds - fastest_seconds)
    return round(max_bonus * max(0.0, min(1.0, ratio)), 2)


# Estimated amounts flow to assignment NUMERIC(10,2) columns.
MAX_PERSISTED_PRICE = 99_999_999.99


def estimate_execution_price(candidate: RatingCandidate, plan: RoutePlan) -> float | None:
    if (
        candidate.base_price is None or candidate.price_per_minute is None
        or plan.approach is None or plan.tow is None
    ):
        return None
    if candidate.price_per_minute == 0:
        price = round(candidate.base_price, 2)
    else:
        travel_minutes = (plan.approach.duration_seconds + plan.tow.duration_seconds) / 60.0
        price = round(candidate.base_price + candidate.price_per_minute * travel_minutes, 2)
    return price if 0 <= price <= MAX_PERSISTED_PRICE else None


class _OrderField(Enum):
    OMITTED = 'omitted'


class ContractorRatingService:
    def __init__(
        self, session: AsyncSession, policy: RatingPolicy | None = None, *, routing: RoutingService | None = None,
    ):
        self.session = session
        self.policy = policy or RatingPolicy()
        self.routing = routing

    async def seed_demo_contractors(self) -> None:
        """Добавляет пять демонстрационных исполнителей"""
        demos = [
            ("CTR-001", "Эвакуатор Север", 59.9386, 30.3141),
            ("CTR-002", "Городская помощь", 59.9343, 30.3351),
            ("CTR-003", "АвтоТранс", 59.9270, 30.3110),
            ("CTR-004", "Новый исполнитель", 59.9450, 30.2900),
            ("CTR-005", "Профи-Эвакуация", 59.9200, 30.3500),
        ]
        profile = {"height_m": 2.8, "width_m": 2.2, "length_m": 6.5, "weight_t": 3.5}
        for contractor_id, name, lat, lon in demos:
            existing = await self.session.get(Contractor, contractor_id)
            if existing is None:
                self.session.add(Contractor(
                    id=contractor_id, name=name, latitude=lat, longitude=lon,
                    empty_profile=profile, loaded_profile=profile, is_active=True,
                ))
                self.session.add(ContractorRating(contractor_id=contractor_id, score=self.policy.neutral_score,
                    is_neutral=True, total_orders=0, evidence_orders=0, note="Новый исполнитель - нейтральный рейтинг"))
        await self.session.flush()

    async def _lock_contractor(self, contractor_id: str) -> None:
        # Match the completion lock. Flush only after acquiring it, so lock waiters
        # can read the prior writer's committed orders before they recalculate.
        with self.session.no_autoflush:
            locked_id = await self.session.scalar(
                select(Contractor.id).where(Contractor.id == contractor_id).with_for_update(key_share=True)
            )
        if locked_id is None:
            raise ValueError(f"Исполнитель {contractor_id} не найден")

    async def recalculate_contractor(self, contractor_id: str) -> ContractorRating:
        await self._lock_contractor(contractor_id)
        return await self._recalculate_locked(contractor_id)

    async def _recalculate_locked(self, contractor_id: str) -> ContractorRating:
        await self.session.flush()
        result = await self.session.execute(
            select(ContractorOrder)
            .where(ContractorOrder.contractor_id == contractor_id)
            .execution_options(populate_existing=True)
        )
        calculated = calculate_historical_score(list(result.scalars().all()), self.policy)
        rating = await self.session.get(ContractorRating, contractor_id, populate_existing=True)
        if rating is None:
            rating = ContractorRating(contractor_id=contractor_id)
            self.session.add(rating)
        for key, value in calculated.items():
            setattr(rating, key, value)
        rating.updated_at = datetime.now(UTC)
        await self.session.flush()
        return rating

    async def record_closed_order(
        self, *, contractor_id: str, order_id: str,
        response_minutes: float | None | _OrderField = _OrderField.OMITTED,
        deadline_met: bool | None | _OrderField = _OrderField.OMITTED,
        successful: bool | None | _OrderField = _OrderField.OMITTED,
        offered_at: datetime | None | _OrderField = _OrderField.OMITTED,
        accepted_at: datetime | None | _OrderField = _OrderField.OMITTED,
        completed_at: datetime | None | _OrderField = _OrderField.OMITTED,
        cancelled: bool | _OrderField = _OrderField.OMITTED,
        excluded: bool | _OrderField = _OrderField.OMITTED,
        cancellation_reason: str | None | _OrderField = _OrderField.OMITTED,
        accepted_attempt_timestamps: tuple[datetime, datetime] | None = None,
    ) -> ContractorRating:
        """Update supplied order fields, then recalculate the contractor's rating."""
        if cancelled is None or excluded is None:
            raise ValueError("closed_order_flags_require_boolean")
        await self._lock_contractor(contractor_id)
        await self.session.flush()
        result = await self.session.execute(
            select(ContractorOrder)
            .where(ContractorOrder.contractor_id == contractor_id, ContractorOrder.order_id == order_id)
            .execution_options(populate_existing=True)
        )
        order = result.scalar_one_or_none()
        if order is None:
            order = ContractorOrder(contractor_id=contractor_id, order_id=order_id)
            self.session.add(order)
        updates = {
            "response_minutes": response_minutes,
            "deadline_met": deadline_met,
            "successful": successful,
            "offered_at": offered_at,
            "accepted_at": accepted_at,
            "completed_at": completed_at,
            "cancelled": cancelled,
            "excluded": excluded,
            "cancellation_reason": cancellation_reason,
        }
        for field, value in updates.items():
            if value is not _OrderField.OMITTED:
                setattr(order, field, value)
        if (
            accepted_attempt_timestamps is not None
            and offered_at is _OrderField.OMITTED
            and accepted_at is _OrderField.OMITTED
        ):
            offered, accepted = accepted_attempt_timestamps
            # Fill gaps only when the persisted data agrees with this pair of events.
            if order.offered_at in (None, offered) and order.accepted_at in (None, accepted):
                order.offered_at, order.accepted_at = offered, accepted
        return await self._recalculate_locked(contractor_id)

    async def rank(
        self, snapshot: DispatchSnapshot, candidates: Sequence[RatingCandidate],
    ) -> RatingResult:
        """Ранжирует переданную модулем 2 технику по истории, ETA до подачи и стоимости"""
        version = self.policy.rules_version
        if not candidates:
            return RatingResult(status=RouteStatus.NO_ROUTE, reason="no_candidates", rules_version=version)
        if self.routing is None:
            raise ValueError("Для ранжирования требуется сервис маршрутизации")

        plans = [await self.routing.plan_for_dispatch(snapshot, candidate.truck) for candidate in candidates]
        diagnostics = RankingDiagnostics()
        eligible = []
        for candidate, plan in zip(candidates, plans, strict=True):
            if plan.status == RouteStatus.OK and plan.approach is not None and plan.tow is not None:
                price = estimate_execution_price(candidate, plan)
                if price is None and candidate.base_price is not None and candidate.price_per_minute is not None:
                    diagnostics.unrepresentable_estimated_price += 1
                eligible.append((candidate, plan.approach.duration_seconds, price))
            if plan.failed_leg is not None and plan.reason is not None:
                by_reason = diagnostics.routing_failures.setdefault(plan.failed_leg, {})
                by_reason[plan.reason] = by_reason.get(plan.reason, 0) + 1
            if "pickup" in plan.missing_fields or "destination" in plan.missing_fields:
                diagnostics.missing_request_geometry += 1
            if any(field.startswith("truck.") for field in plan.missing_fields):
                diagnostics.missing_contractor_profile += 1
        if not eligible:
            # При полном сбое сначала сообщаем об ошибке провайдера.
            for status in (RouteStatus.PROVIDER_ERROR, RouteStatus.NEEDS_CLARIFICATION, RouteStatus.NO_ROUTE):
                failures = [plan for plan in plans if plan.status == status]
                if failures:
                    missing_fields = tuple(sorted({field for plan in failures for field in plan.missing_fields}))
                    reason = next((plan.reason for plan in failures if plan.reason is not None), None)
                    diagnostics.route_status = status
                    if status == RouteStatus.PROVIDER_ERROR:
                        diagnostics.provider_failure_code = reason or RoutingFailure.INVALID_RESPONSE
                    return RatingResult(
                        status=status, missing_fields=missing_fields, reason=reason, rules_version=version,
                        diagnostics=diagnostics,
                    )
            diagnostics.route_status = RouteStatus.PROVIDER_ERROR
            diagnostics.provider_failure_code = RoutingFailure.INVALID_RESPONSE
            return RatingResult(
                status=RouteStatus.PROVIDER_ERROR, reason=RoutingFailure.INVALID_RESPONSE, rules_version=version,
                diagnostics=diagnostics,
            )

        contractor_ids = {candidate.contractor_id for candidate, _, _ in eligible}
        result = await self.session.execute(
            select(ContractorRating).where(ContractorRating.contractor_id.in_(contractor_ids))
        )
        scores = {rating.contractor_id: rating.score for rating in result.scalars()}
        fastest = min(eta for _, eta, _ in eligible)
        slowest = max(eta for _, eta, _ in eligible)
        known_prices = [price for _, _, price in eligible if price is not None]
        cheapest = min(known_prices, default=0.0)
        most_expensive = max(known_prices, default=0.0)
        scored = []
        for candidate, eta, price in eligible:
            price_bonus = 0.0
            if price is not None and cheapest < most_expensive:
                price_bonus = proximity_bonus(price, cheapest, most_expensive, self.policy.max_price_bonus)
            historical_score = scores.get(candidate.contractor_id, self.policy.neutral_score)
            eta_bonus = proximity_bonus(eta, fastest, slowest, self.policy.max_proximity_bonus)
            scored.append((candidate, eta, round(historical_score + eta_bonus + price_bonus, 2), price))
        scored.sort(key=lambda entry: (-entry[2], entry[1], entry[0].contractor_id, (entry[0].truck_id or "")))
        diagnostics.route_status = RouteStatus.OK
        return RatingResult(
            status=RouteStatus.OK, rules_version=version, diagnostics=diagnostics,
            ranked_candidates=[
                RankedCandidate(
                    contractor_id=candidate.contractor_id, truck_id=candidate.truck_id,
                    rank=rank, score=score, eta_to_pickup_seconds=eta, estimated_price=price,
                )
                for rank, (candidate, eta, score, price) in enumerate(scored, start=1)
            ],
        )
