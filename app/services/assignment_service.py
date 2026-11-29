from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from config import Settings, settings
from models.assignment import (
    Assignment,
    AssignmentAttempt,
    AssignmentStatus,
    AttemptStatus,
    Recommendation,
)
from models.contractor import Contractor
from models.request import RequestStatus, ServiceRequest
from schemas.selection_contracts import (
    AssignmentConfirmedEvent,
    EscalationEvent,
    EscalationReason,
    OfferNotification,
    RankedCandidate,
)
from services.candidate_filter import build_ranking_request, select_candidates
from services.request_dispatch import RequestDispatchService
from services.request_history import record_status_transition
from services.selection_contracts import (
    Module5Client,
    RankingClient,
    RankingServiceError,
)
from services.selection_factory import create_module5_client, create_ranking_client

logger = logging.getLogger(__name__)


class AssignmentError(Exception):
    """Базовая ошибка бизнес-логики назначения исполнителя."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


class AssignmentNotFoundError(AssignmentError):
    def __init__(self) -> None:
        super().__init__("assignment_not_found", "Процесс подбора не найден")


class AttemptNotFoundError(AssignmentError):
    def __init__(self) -> None:
        super().__init__("attempt_not_found", "Попытка назначения не найдена")


class AttemptConflictError(AssignmentError):
    def __init__(self, code: str = "attempt_not_active") -> None:
        super().__init__(code, f"Действие недопустимо для текущей попытки ({code})")


class AttemptExpiredError(AssignmentError):
    def __init__(self) -> None:
        super().__init__("attempt_expired", "Срок ответа по попытке истёк")


@dataclass(frozen=True)
class _PostCommitAction:
    offer: OfferNotification | None = None
    confirmed: AssignmentConfirmedEvent | None = None
    escalation: EscalationEvent | None = None


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


def _parse_uuid_or_none(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError):
        return None


class AssignmentService:
    """Ядро модуля 2: каскадный подбор, обработка ответов, тайм-ауты и эскалация."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        ranking_client: RankingClient | None = None,
        module5_client: Module5Client | None = None,
        app_settings: Settings = settings,
    ) -> None:
        self._sessions = sessions
        self._settings = app_settings
        self._dispatch_service = RequestDispatchService(sessions)
        self._ranking_client = ranking_client or create_ranking_client(app_settings)
        self._module5_client = module5_client or create_module5_client(app_settings)

    async def start_assignment(
        self,
        request_id: uuid.UUID,
        *,
        now: datetime | None = None,
    ) -> Assignment:
        """Принимает готовую заявку от МС1, ранжирует топ-10 через МС3 и запускает каскад."""
        current_time = _utc_now(now)
        window_expires_at = current_time + timedelta(
            seconds=self._settings.SELECTION_WINDOW_TIMEOUT_SECONDS
        )

        # 1. Атомарно забираем заявку у МС1 (parsed -> dispatching)
        snapshot = await self._dispatch_service.claim_dispatch(request_id)

        # 2. Жёсткий фильтр + топ-10 ближайших (без блокировки)
        async with self._sessions() as db:
            selection = await select_candidates(
                db,
                snapshot,
                limit=self._settings.SELECTION_CANDIDATES_LIMIT,
            )

        if not selection.candidates:
            return await self._create_escalated_assignment(
                request_id=snapshot.id,
                request_revision=snapshot.revision,
                reason=EscalationReason.NO_CANDIDATES,
                details={
                    "total_available_checked": selection.total_available_checked,
                    "rejected_counts": selection.rejected_counts,
                },
                started_at=current_time,
                window_expires_at=window_expires_at,
            )

        # 3. Запрос ранжирования в МС3 (вне транзакции БД)
        ranking_request = build_ranking_request(snapshot, selection.candidates)
        try:
            ranking_response = await self._ranking_client.rank_candidates(ranking_request)
        except (RankingServiceError, Exception) as exc:
            logger.exception("Ошибка ранжирования в МС3 для request_id=%s", snapshot.id)
            return await self._create_escalated_assignment(
                request_id=snapshot.id,
                request_revision=snapshot.revision,
                reason=EscalationReason.RANKING_UNAVAILABLE,
                details={"error": str(exc)},
                started_at=current_time,
                window_expires_at=window_expires_at,
            )

        if not ranking_response.candidates:
            return await self._create_escalated_assignment(
                request_id=snapshot.id,
                request_revision=snapshot.revision,
                reason=EscalationReason.NO_CANDIDATES,
                details={"rules_version": ranking_response.rules_version},
                started_at=current_time,
                window_expires_at=window_expires_at,
            )

        ranked_candidates = sorted(
            ranking_response.candidates,
            key=lambda candidate: (candidate.rank, str(candidate.contractor_id)),
        )

        # 4. Сохраняем Recommendation, Assignment и запускаем попытку №1
        action = _PostCommitAction()
        async with self._sessions.begin() as db:
            recommendation = Recommendation(
                request_id=snapshot.id,
                request_revision=snapshot.revision,
                rules_version=ranking_response.rules_version,
                candidates=[
                    c.model_dump(mode="json") for c in ranked_candidates
                ],
            )
            db.add(recommendation)
            await db.flush()

            assignment = Assignment(
                request_id=snapshot.id,
                request_revision=snapshot.revision,
                recommendation_id=recommendation.id,
                status=AssignmentStatus.SEARCHING,
                current_attempt_order=0,
                window_started_at=current_time,
                window_expires_at=window_expires_at,
            )
            db.add(assignment)
            await db.flush()

            assignment_id = assignment.id
            action = await self._advance_or_escalate_locked(
                db,
                assignment,
                recommendation_candidates=ranked_candidates,
                tried_contractor_ids=set(),
                now=current_time,
            )

        # 5. Отправляем уведомление в МС5 вне транзакции
        await self._execute_post_commit(action)
        return await self.get_assignment(assignment_id)

    async def accept_attempt(
        self,
        assignment_id: uuid.UUID,
        attempt_id: uuid.UUID,
        *,
        now: datetime | None = None,
    ) -> Assignment:
        """Фиксирует согласие исполнителя и завершает подбор (dispatching -> assigned)."""
        current_time = _utc_now(now)
        action = _PostCommitAction()
        expired_error = False

        async with self._sessions.begin() as db:
            assignment = await self._load_assignment_for_update(db, assignment_id)
            attempt = self._find_attempt(assignment, attempt_id)

            if attempt.status == AttemptStatus.TIMEOUT:
                attempt.late_response_at = current_time
                expired_error = True
            elif (
                attempt.status != AttemptStatus.OFFERED
                or assignment.status != AssignmentStatus.SEARCHING
            ):
                raise AttemptConflictError("attempt_not_active")
            elif current_time >= attempt.expires_at or current_time >= assignment.window_expires_at:
                attempt.status = AttemptStatus.TIMEOUT
                attempt.late_response_at = current_time
                attempt.reason = (
                    "window_timeout"
                    if current_time >= assignment.window_expires_at
                    else "attempt_timeout"
                )
                action = await self._advance_or_escalate_locked(
                    db,
                    assignment,
                    recommendation_candidates=self._parse_recommendation(assignment),
                    tried_contractor_ids={a.contractor_id for a in assignment.attempts},
                    now=current_time,
                )
                expired_error = True
            else:
                contractor = await db.scalar(
                    select(Contractor)
                    .where(Contractor.id == attempt.contractor_id)
                    .with_for_update()
                )
                if (
                    contractor is None
                    or not contractor.is_active
                    or not contractor.is_available
                    or contractor.active_requests_count >= contractor.max_concurrent_requests
                ):
                    raise AttemptConflictError("contractor_unavailable")

                request = await db.scalar(
                    select(ServiceRequest)
                    .where(ServiceRequest.id == assignment.request_id)
                    .with_for_update()
                )
                if request is None or request.status != RequestStatus.DISPATCHING:
                    raise AttemptConflictError("request_not_dispatching")

                attempt.status = AttemptStatus.ACCEPTED
                attempt.responded_at = current_time

                assignment.status = AssignmentStatus.ASSIGNED
                assignment.assigned_contractor_id = attempt.contractor_id
                assignment.assigned_truck_id = attempt.truck_id
                assignment.completed_at = current_time

                eta_minutes = (
                    max(1, math.ceil(attempt.eta_to_pickup_seconds / 60.0))
                    if attempt.eta_to_pickup_seconds is not None
                    else None
                )
                contractor.active_requests_count += 1
                request.assigned_contractor_id = _parse_uuid_or_none(attempt.contractor_id)
                request.estimated_arrival_minutes = eta_minutes
                await record_status_transition(
                    db,
                    request,
                    RequestStatus.ASSIGNED,
                    "contractor_accepted",
                )

                action = _PostCommitAction(
                    confirmed=AssignmentConfirmedEvent(
                        assignment_id=assignment.id,
                        request_id=assignment.request_id,
                        contractor_id=attempt.contractor_id,
                        estimated_arrival_minutes=eta_minutes,
                        assigned_at=current_time,
                    )
                )

        await self._execute_post_commit(action)
        if expired_error:
            raise AttemptExpiredError()
        return await self.get_assignment(assignment_id)

    async def reject_attempt(
        self,
        assignment_id: uuid.UUID,
        attempt_id: uuid.UUID,
        *,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> Assignment:
        """Фиксирует отказ исполнителя и переводит каскад к следующему кандидату."""
        current_time = _utc_now(now)
        action = _PostCommitAction()
        expired_error = False

        async with self._sessions.begin() as db:
            assignment = await self._load_assignment_for_update(db, assignment_id)
            attempt = self._find_attempt(assignment, attempt_id)

            if attempt.status == AttemptStatus.TIMEOUT:
                attempt.late_response_at = current_time
                expired_error = True
            elif (
                attempt.status != AttemptStatus.OFFERED
                or assignment.status != AssignmentStatus.SEARCHING
            ):
                raise AttemptConflictError("attempt_not_active")
            elif current_time >= attempt.expires_at or current_time >= assignment.window_expires_at:
                attempt.status = AttemptStatus.TIMEOUT
                attempt.late_response_at = current_time
                attempt.reason = (
                    "window_timeout"
                    if current_time >= assignment.window_expires_at
                    else "attempt_timeout"
                )
                action = await self._advance_or_escalate_locked(
                    db,
                    assignment,
                    recommendation_candidates=self._parse_recommendation(assignment),
                    tried_contractor_ids={a.contractor_id for a in assignment.attempts},
                    now=current_time,
                )
                expired_error = True
            else:
                attempt.status = AttemptStatus.REJECTED
                attempt.responded_at = current_time
                attempt.reason = (reason or "contractor_rejected")[:255]

                action = await self._advance_or_escalate_locked(
                    db,
                    assignment,
                    recommendation_candidates=self._parse_recommendation(assignment),
                    tried_contractor_ids={a.contractor_id for a in assignment.attempts},
                    now=current_time,
                )

        await self._execute_post_commit(action)
        if expired_error:
            raise AttemptExpiredError()
        return await self.get_assignment(assignment_id)

    async def process_expired_attempts(
        self,
        *,
        now: datetime | None = None,
    ) -> list[uuid.UUID]:
        """Обрабатывает просроченные офферы и истёкшие SLA-окна по всем активным подборам."""
        current_time = _utc_now(now)

        expired_attempt_exists = exists(
            select(AssignmentAttempt.id).where(
                AssignmentAttempt.assignment_id == Assignment.id,
                AssignmentAttempt.status == AttemptStatus.OFFERED,
                AssignmentAttempt.expires_at <= current_time,
            )
        )
        async with self._sessions() as db:
            assignment_ids = list(
                (
                    await db.scalars(
                        select(Assignment.id).where(
                            Assignment.status == AssignmentStatus.SEARCHING,
                            or_(
                                Assignment.window_expires_at <= current_time,
                                expired_attempt_exists,
                            ),
                        )
                    )
                ).all()
            )

        processed: list[uuid.UUID] = []
        for assignment_id in assignment_ids:
            action = _PostCommitAction()
            changed = False

            async with self._sessions.begin() as db:
                assignment = await self._load_assignment_for_update(db, assignment_id)
                if assignment.status != AssignmentStatus.SEARCHING:
                    continue

                window_expired = current_time >= assignment.window_expires_at
                for attempt in assignment.attempts:
                    if attempt.status == AttemptStatus.OFFERED and (
                        window_expired or current_time >= attempt.expires_at
                    ):
                        attempt.status = AttemptStatus.TIMEOUT
                        attempt.reason = (
                            "window_timeout" if window_expired else "attempt_timeout"
                        )
                        changed = True

                if window_expired or changed:
                    action = await self._advance_or_escalate_locked(
                        db,
                        assignment,
                        recommendation_candidates=self._parse_recommendation(assignment),
                        tried_contractor_ids={a.contractor_id for a in assignment.attempts},
                        now=current_time,
                    )
                    changed = True

            if changed:
                await self._execute_post_commit(action)
                processed.append(assignment_id)

        return processed

    async def get_assignment(self, assignment_id: uuid.UUID) -> Assignment:
        """Возвращает процесс подбора вместе с попытками и снимком ранжирования."""
        async with self._sessions() as db:
            assignment = await db.scalar(
                select(Assignment)
                .where(Assignment.id == assignment_id)
                .options(
                    selectinload(Assignment.attempts),
                    selectinload(Assignment.recommendation),
                )
            )
            if assignment is None:
                raise AssignmentNotFoundError()
            return assignment

    async def get_latest_assignment_for_request(
        self,
        request_id: uuid.UUID,
    ) -> Assignment | None:
        """Возвращает последний процесс подбора по заявке."""
        async with self._sessions() as db:
            return await db.scalar(
                select(Assignment)
                .where(Assignment.request_id == request_id)
                .order_by(Assignment.created_at.desc())
                .options(
                    selectinload(Assignment.attempts),
                    selectinload(Assignment.recommendation),
                )
            )

    # --- Внутренние хелперы ---

    async def _create_escalated_assignment(
        self,
        *,
        request_id: uuid.UUID,
        request_revision: int,
        reason: EscalationReason,
        details: dict[str, Any],
        started_at: datetime,
        window_expires_at: datetime,
    ) -> Assignment:
        async with self._sessions.begin() as db:
            assignment = Assignment(
                request_id=request_id,
                request_revision=request_revision,
                status=AssignmentStatus.ESCALATED,
                current_attempt_order=0,
                window_started_at=started_at,
                window_expires_at=window_expires_at,
                escalation_reason=reason.value,
                escalation_details=details,
                completed_at=started_at,
            )
            db.add(assignment)
            await db.flush()

            request = await db.scalar(
                select(ServiceRequest)
                .where(ServiceRequest.id == request_id)
                .with_for_update()
            )
            if request is not None and request.status == RequestStatus.DISPATCHING:
                await record_status_transition(
                    db,
                    request,
                    RequestStatus.ESCALATED,
                    f"assignment_{reason.value}",
                )

            assignment_id = assignment.id
            event = EscalationEvent(
                assignment_id=assignment.id,
                request_id=request_id,
                request_revision=request_revision,
                reason=reason,
                attempts_made=0,
                details=details,
                escalated_at=started_at,
            )

        await self._execute_post_commit(_PostCommitAction(escalation=event))
        return await self.get_assignment(assignment_id)

    async def _load_assignment_for_update(
        self,
        db: AsyncSession,
        assignment_id: uuid.UUID,
    ) -> Assignment:
        assignment = await db.scalar(
            select(Assignment)
            .where(Assignment.id == assignment_id)
            .with_for_update()
            .options(
                selectinload(Assignment.attempts),
                selectinload(Assignment.recommendation),
            )
        )
        if assignment is None:
            raise AssignmentNotFoundError()
        return assignment

    @staticmethod
    def _find_attempt(
        assignment: Assignment,
        attempt_id: uuid.UUID,
    ) -> AssignmentAttempt:
        for attempt in assignment.attempts:
            if attempt.id == attempt_id:
                return attempt
        raise AttemptNotFoundError()

    @staticmethod
    def _parse_recommendation(assignment: Assignment) -> list[RankedCandidate]:
        if assignment.recommendation is None or not assignment.recommendation.candidates:
            return []
        candidates = [
            RankedCandidate.model_validate(item)
            for item in assignment.recommendation.candidates
        ]
        return sorted(
            candidates,
            key=lambda candidate: (candidate.rank, str(candidate.contractor_id)),
        )

    async def _advance_or_escalate_locked(
        self,
        db: AsyncSession,
        assignment: Assignment,
        *,
        recommendation_candidates: list[RankedCandidate],
        tried_contractor_ids: set[str],
        now: datetime,
    ) -> _PostCommitAction:
        """Создаёт следующую попытку или завершает подбор эскалацией (внутри открытой транзакции)."""
        if now >= assignment.window_expires_at:
            return await self._escalate_locked(
                db,
                assignment,
                reason=EscalationReason.WINDOW_TIMEOUT,
                details={
                    "window_expires_at": assignment.window_expires_at.isoformat(),
                    "attempts_made": assignment.current_attempt_order,
                },
                now=now,
            )

        remaining = [
            c for c in recommendation_candidates if c.contractor_id not in tried_contractor_ids
        ]
        if not remaining:
            return await self._escalate_locked(
                db,
                assignment,
                reason=EscalationReason.ALL_CANDIDATES_EXHAUSTED,
                details={"attempts_made": assignment.current_attempt_order},
                now=now,
            )

        # Проверяем актуальную доступность оставшихся кандидатов в БД
        remaining_ids = [c.contractor_id for c in remaining]
        contractors = {
            c.id: c
            for c in (
                await db.scalars(
                    select(Contractor).where(Contractor.id.in_(remaining_ids))
                )
            ).all()
        }

        chosen_ranked: RankedCandidate | None = None
        chosen_contractor: Contractor | None = None
        for candidate in remaining:
            contractor = contractors.get(candidate.contractor_id)
            if (
                contractor is not None
                and contractor.is_active
                and contractor.is_available
                and contractor.active_requests_count < contractor.max_concurrent_requests
            ):
                chosen_ranked = candidate
                chosen_contractor = contractor
                break

        if chosen_ranked is None or chosen_contractor is None:
            return await self._escalate_locked(
                db,
                assignment,
                reason=EscalationReason.ALL_CANDIDATES_EXHAUSTED,
                details={
                    "attempts_made": assignment.current_attempt_order,
                    "skipped_unavailable_candidates": len(remaining),
                },
                now=now,
            )

        next_order = assignment.current_attempt_order + 1
        attempt_expires_at = min(
            now + timedelta(seconds=self._settings.SELECTION_ATTEMPT_TIMEOUT_SECONDS),
            assignment.window_expires_at,
        )

        attempt = AssignmentAttempt(
            assignment_id=assignment.id,
            contractor_id=chosen_ranked.contractor_id,
            truck_id=chosen_ranked.truck_id,
            attempt_order=next_order,
            rank=chosen_ranked.rank,
            score=chosen_ranked.score,
            eta_to_pickup_seconds=chosen_ranked.eta_to_pickup_seconds,
            status=AttemptStatus.OFFERED,
            offered_at=now,
            expires_at=attempt_expires_at,
        )
        db.add(attempt)
        assignment.current_attempt_order = next_order
        await db.flush()

        request = await db.get(ServiceRequest, assignment.request_id)
        offer = OfferNotification(
            assignment_id=assignment.id,
            attempt_id=attempt.id,
            request_id=assignment.request_id,
            contractor_id=chosen_contractor.id,
            company_name=chosen_contractor.name,
            contact_phone=chosen_contractor.contact_phone,
            attempt_order=next_order,
            city=request.city if request and request.city else "",
            location_address=request.location_address if request and request.location_address else "",
            destination_address=(
                request.destination_address if request and request.destination_address else ""
            ),
            vehicle_category=request.vehicle_category if request and request.vehicle_category else "",
            eta_to_pickup_seconds=chosen_ranked.eta_to_pickup_seconds,
            expires_at=attempt_expires_at,
        )
        return _PostCommitAction(offer=offer)

    async def _escalate_locked(
        self,
        db: AsyncSession,
        assignment: Assignment,
        *,
        reason: EscalationReason,
        details: dict[str, Any],
        now: datetime,
    ) -> _PostCommitAction:
        assignment.status = AssignmentStatus.ESCALATED
        assignment.escalation_reason = reason.value
        assignment.escalation_details = details
        assignment.completed_at = now

        request = await db.scalar(
            select(ServiceRequest)
            .where(ServiceRequest.id == assignment.request_id)
            .with_for_update()
        )
        if request is not None and request.status == RequestStatus.DISPATCHING:
            await record_status_transition(
                db,
                request,
                RequestStatus.ESCALATED,
                f"assignment_{reason.value}",
            )

        event = EscalationEvent(
            assignment_id=assignment.id,
            request_id=assignment.request_id,
            request_revision=assignment.request_revision,
            reason=reason,
            attempts_made=assignment.current_attempt_order,
            details=details,
            escalated_at=now,
        )
        return _PostCommitAction(escalation=event)

    async def _execute_post_commit(self, action: _PostCommitAction) -> None:
        try:
            if action.offer is not None:
                await self._module5_client.send_offer(action.offer)
            if action.confirmed is not None:
                await self._module5_client.notify_assigned(action.confirmed)
            if action.escalation is not None:
                await self._module5_client.notify_escalation(action.escalation)
        except Exception:
            logger.exception("Ошибка отправки события в МС5 после фиксации транзакции")