from __future__ import annotations

from schemas.selection_contracts import (
    RankedCandidate,
    RankingCandidateInput,
    RankingRequest,
    RankingResponse,
)


class MockRankingClient:
    """Локальный мок модуля 3 для автономной работы и тестирования МС2."""

    RULES_VERSION = "mock-ranking-v1"
    AVG_URBAN_SPEED_KMH = 30.0
    DISPATCH_OVERHEAD_MINUTES = 5.0

    async def rank_candidates(self, payload: RankingRequest) -> RankingResponse:
        scored: list[tuple[float, RankingCandidateInput, float | None]] = []

        for candidate in payload.candidates:
            eta_seconds = self._estimate_eta_seconds(candidate)
            score = self._calculate_score(candidate, eta_seconds)
            scored.append((score, candidate, eta_seconds))

        # Сортируем по убыванию скора, при равенстве — по UUID для воспроизводимости
        scored.sort(key=lambda item: (-item[0], str(item[1].contractor_id)))

        ranked = [
            RankedCandidate(
                contractor_id=candidate.contractor_id,
                rank=index,
                score=round(score, 4),
                eta_to_pickup_seconds=round(eta_seconds, 1) if eta_seconds is not None else None,
                distance_km=candidate.straight_line_distance_km,
                explanation={
                    "provider": "mock",
                    "rating": candidate.rating,
                    "straight_line_distance_km": candidate.straight_line_distance_km,
                    "active_load": f"{candidate.active_requests_count}/{candidate.max_concurrent_requests}",
                },
            )
            for index, (score, candidate, eta_seconds) in enumerate(scored, start=1)
        ]

        return RankingResponse(rules_version=self.RULES_VERSION, candidates=ranked)

    def _estimate_eta_seconds(self, candidate: RankingCandidateInput) -> float | None:
        if candidate.straight_line_distance_km is not None:
            # Дорожный коэффициент ~1.3 к расстоянию по прямой + время на выезд
            road_km = candidate.straight_line_distance_km * 1.3
            travel_minutes = (road_km / self.AVG_URBAN_SPEED_KMH) * 60.0
            return (travel_minutes + self.DISPATCH_OVERHEAD_MINUTES) * 60.0
        if candidate.avg_response_minutes is not None:
            return float(candidate.avg_response_minutes * 60)
        return None

    def _calculate_score(
        self,
        candidate: RankingCandidateInput,
        eta_seconds: float | None,
    ) -> float:
        if candidate.rating is None:
            rating_norm = 0.7
        elif candidate.rating > 5.0:
            rating_norm = max(0.0, min(1.0, candidate.rating / 100.0))
        else:
            rating_norm = max(0.0, min(1.0, candidate.rating / 5.0))

        load_ratio = candidate.active_requests_count / max(candidate.max_concurrent_requests, 1)
        availability_norm = max(0.0, 1.0 - load_ratio)

        if eta_seconds is not None:
            eta_minutes = eta_seconds / 60.0
            eta_norm = max(0.0, 1.0 - min(eta_minutes, 90.0) / 90.0)
        else:
            eta_norm = 0.5

        return 0.5 * eta_norm + 0.35 * rating_norm + 0.15 * availability_norm