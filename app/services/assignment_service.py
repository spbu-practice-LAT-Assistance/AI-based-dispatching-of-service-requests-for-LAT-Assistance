from __future__ import annotations

import asyncio
import logging
import math
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import exists, or_, select
from sqlalchemy.exc import DBAPIError, TimeoutError as SQLAlchemyTimeoutError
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
from models.dispatch_operation import DispatchOperation, DispatchOperationStatus as DispatchState
from models.request import RequestStatus, ServiceRequest
from schemas.assignment import OperatorAnswer, OperatorClarificationRequest, OperatorClarificationResponse
from schemas.selection_contracts import (
    AssignmentConfirmedEvent,
    EscalationEvent,
    EscalationReason,
    OfferNotification,
    RankedCandidate,
)
from services.assignment_clarification import (
    AwaitingOperator, RevisionConflict, claim_answer, operator_snapshot, request_operator_clarification,
)
from services.candidate_filter import build_ranking_request, select_candidates
from services.dispatch_operations import (
    ACTIVE_STATES, acquire, bound_lock_wait, database_now, existing_result, finish, lock_operation, lock_request,
    log_transition, owns, preparation_remaining, schedule_retry,
)
from services.request_dispatch import (
    DispatchCode, DispatchError, DispatchSnapshot, RequestDispatchService, check_dispatch_readiness,
)
from services.request_history import record_status_transition
from services.selection_contracts import (
    Module5Client,
    RankingClient,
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


class DispatchOwnershipLost(AssignmentError):
    def __init__(self) -> None:
        super().__init__("dispatch_ownership_lost")


@dataclass(frozen=True)
class _PendingM5Action:
    offer: OfferNotification | None = None
    confirmed: AssignmentConfirmedEvent | None = None
    escalation: EscalationEvent | None = None


@dataclass(frozen=True)
class _PreparedAssignment:
    candidates: tuple[RankedCandidate, ...] = ()
    rules_version: str | None = None
    escalation_reason: EscalationReason | None = None
    details: dict[str, Any] | None = None


def _temporary_preparation_failure(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError, SQLAlchemyTimeoutError)):
        return True
    if isinstance(exc, DBAPIError):
        sqlstate = getattr(exc.orig, "sqlstate", "") or ""
        return exc.connection_invalidated or sqlstate.startswith("08") or sqlstate in {"40001", "40P01", "57P01"}
    return False


async def _decision_time(db: AsyncSession, now: datetime | None) -> datetime:
    if now is None:
        return await database_now(db)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


def _parse_uuid_or_none(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError):
        return None


def _to_decimal_or_none(value: float | Decimal | None) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(round(float(value), 2)))


def _to_float_or_none(value: float | Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value)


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
        self._dispatch_service = RequestDispatchService(sessions, app_settings)
        self._ranking_client = ranking_client or create_ranking_client(app_settings, sessions=sessions)
        self._module5_client = module5_client or create_module5_client(app_settings)

    async def clarify_fields(
        self, request_id: uuid.UUID, payload: OperatorClarificationRequest,
    ) -> OperatorClarificationResponse:
        return await request_operator_clarification(self._sessions, request_id, payload)

    async def submit_operator_answer(self, case_id: uuid.UUID, answer: OperatorAnswer) -> Assignment:
        token = uuid.uuid4()
        async with self._sessions.begin() as db:
            snapshot = await claim_answer(db, case_id, answer, token, self._settings)
        return await self._run_owned_dispatch(snapshot, token)

    async def start_assignment(self, request_id: uuid.UUID) -> Assignment:
        """Запускает подбор либо передаёт недостающие координаты оператору."""
        token = uuid.uuid4()
        try:
            snapshot = await self._dispatch_service.claim_dispatch(request_id, owner_token=token)
        except DispatchError as exc:
            if exc.code not in (DispatchCode.ROUTE_GEOMETRY_REQUIRED, DispatchCode.ALREADY_STARTED):
                raise
            try:
                pending = await request_operator_clarification(self._sessions, request_id)
            except RevisionConflict:
                raise DispatchError(DispatchCode.NOT_READY) from None
            raise AwaitingOperator(pending) from None
        return await self._run_owned_dispatch(snapshot, token)

    async def _run_owned_dispatch(self, snapshot: DispatchSnapshot, token: uuid.UUID) -> Assignment:
        async with self._sessions() as db:
            operation = await db.scalar(select(DispatchOperation).where(
                DispatchOperation.request_id == snapshot.id, DispatchOperation.request_revision == snapshot.revision,
            ))
            now = await database_now(db)
            if not owns(operation, token, now):
                raise DispatchOwnershipLost()
            remaining = preparation_remaining(operation, now, self._settings)

        heartbeat = asyncio.create_task(self._maintain_dispatch_lease(snapshot, token))
        try:
            try:
                async with asyncio.timeout(max(0, remaining)):
                    if remaining <= 0:
                        raise TimeoutError("dispatch_preparation_budget")
                    prepared = await self._prepare_assignment(snapshot)
            except Exception as exc:
                result_id = await self._record_preparation_error(snapshot, token, exc)
                if result_id is not None:
                    return await self.get_assignment(result_id)
                raise
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat

        assignment_id = await self._finalize_dispatch(snapshot, token, prepared)
        if assignment_id is None:
            raise AssignmentError("dispatch_unresolved")
        return await self.get_assignment(assignment_id)

    async def _maintain_dispatch_lease(self, snapshot: DispatchSnapshot, token: uuid.UUID) -> None:
        try:
            while True:
                await asyncio.sleep(self._settings.DISPATCH_LEASE_SECONDS / 3)
                if not await self._renew_dispatch_lease(snapshot, token):
                    return
        except Exception as exc:
            logger.warning("dispatch lease renewal interrupted request_id=%s error_type=%s", snapshot.id, type(exc).__name__)

    async def _renew_dispatch_lease(self, snapshot: DispatchSnapshot, token: uuid.UUID) -> bool:
        async with self._sessions.begin() as db:
            request, operation, now = await self._lock_dispatch(db, snapshot.id, snapshot.revision)
            if (
                not owns(operation, token, now) or request.status != RequestStatus.DISPATCHING
                or request.revision != snapshot.revision or request.validated_revision != snapshot.revision
            ):
                if operation is not None:
                    log_transition(operation, "renewal_rejected")
                return False
            operation.lease_expires_at = min(
                operation.deadline_at, now + timedelta(seconds=self._settings.DISPATCH_LEASE_SECONDS),
            )
            operation.updated_at = now
        return True

    async def recover_dispatch(self, request_id: uuid.UUID, revision: int) -> None:
        token = uuid.uuid4()
        async with self._sessions.begin() as db:
            request, operation, now = await self._lock_dispatch(db, request_id, revision)
            if operation is None or operation.status not in ACTIVE_STATES:
                return
            due_at = operation.lease_expires_at or operation.next_attempt_at
            if now < due_at:
                return
            resolved, _ = await self._resolve_existing_dispatch(db, request, operation)
            if resolved:
                return
            now = await database_now(db)
            if preparation_remaining(operation, now, self._settings) <= 0:
                await self._fail_dispatch(db, request, operation, "budget_exhausted")
                return
            if operation.attempt_count >= self._settings.DISPATCH_MAX_ATTEMPTS:
                await self._fail_dispatch(db, request, operation, "attempts_exhausted")
                return
            acquire(operation, token, now, self._settings)
            snapshot = await operator_snapshot(db, request)
            log_transition(operation, "recovered")
        await self._run_owned_dispatch(snapshot, token)

    async def _lock_dispatch(
        self, db: AsyncSession, request_id: uuid.UUID, revision: int,
    ) -> tuple[ServiceRequest | None, DispatchOperation | None, datetime]:
        await bound_lock_wait(db, self._settings)
        request = await lock_request(db, request_id)
        operation = await lock_operation(db, request_id, revision) if request is not None else None
        return request, operation, await database_now(db)

    async def _resolve_existing_dispatch(
        self, db: AsyncSession, request: ServiceRequest, operation: DispatchOperation,
        *, token: uuid.UUID | None = None,
    ) -> tuple[bool, uuid.UUID | None]:
        result_id = None
        code = None
        if request.revision != operation.request_revision or request.validated_revision != operation.request_revision:
            code = "revision_mismatch"
        else:
            result_id, code = await existing_result(db, request.id, operation.request_revision)
            if result_id is None and code is None:
                try:
                    check_dispatch_readiness(request, claimed=True)
                except DispatchError:
                    code = "claimed_request_invalid"
        now = await database_now(db)
        if token is not None:
            self._assert_dispatch_owner(operation, token, now)
        if result_id is not None:
            finish(operation, DispatchState.COMPLETED, now)
            log_transition(operation, "existing_result")
            return True, result_id
        if code:
            finish(operation, DispatchState.MANUAL_REVIEW, now, code)
            log_transition(operation, "manual_review")
            return True, None
        return False, None

    async def _fail_dispatch(
        self, db: AsyncSession, request: ServiceRequest, operation: DispatchOperation, code: str,
        *, token: uuid.UUID | None = None,
    ) -> None:
        await record_status_transition(db, request, RequestStatus.ESCALATED, f"dispatch_{code}")
        await db.flush()
        now = await database_now(db)
        if token is not None:
            self._assert_dispatch_owner(operation, token, now)
        finish(operation, DispatchState.FAILED, now, code)
        log_transition(operation, "failed")

    async def _record_preparation_error(
        self, snapshot: DispatchSnapshot, token: uuid.UUID, exc: Exception,
    ) -> uuid.UUID | None:
        async with self._sessions.begin() as db:
            request, operation, now = await self._lock_dispatch(db, snapshot.id, snapshot.revision)
            if not owns(operation, token, now):
                if operation is not None:
                    log_transition(operation, "retry_rejected")
                return None
            resolved, result_id = await self._resolve_existing_dispatch(db, request, operation, token=token)
            if resolved:
                return result_id
            now = await database_now(db)
            if not owns(operation, token, now):
                return None
            delay = min(2 ** (operation.attempt_count - 1), 8)
            if not _temporary_preparation_failure(exc):
                await self._fail_dispatch(db, request, operation, "preparation_error", token=token)
            elif preparation_remaining(operation, now, self._settings) <= delay:
                await self._fail_dispatch(db, request, operation, "budget_exhausted", token=token)
            elif operation.attempt_count >= self._settings.DISPATCH_MAX_ATTEMPTS:
                await self._fail_dispatch(db, request, operation, "attempts_exhausted", token=token)
            else:
                schedule_retry(operation, now, now + timedelta(seconds=delay), "temporary_preparation_error")
                log_transition(operation, "retry_scheduled")
        return None

    async def _prepare_assignment(self, snapshot: DispatchSnapshot) -> _PreparedAssignment:
        async with self._sessions() as db:
            selection = await select_candidates(
                db,
                snapshot,
                limit=self._settings.SELECTION_CANDIDATES_LIMIT,
            )

        if not selection.candidates:
            return _PreparedAssignment(
                escalation_reason=EscalationReason.NO_CANDIDATES,
                details={
                    "total_available_checked": selection.total_available_checked,
                    "rejected_counts": selection.rejected_counts,
                },
            )

        ranking_request = build_ranking_request(snapshot, selection.candidates)
        try:
            ranking_response = await self._ranking_client.rank_candidates(ranking_request)
        except Exception as exc:
            if _temporary_preparation_failure(exc):
                raise
            logger.warning("Ранжирование недоступно request_id=%s error_type=%s", snapshot.id, type(exc).__name__)
            return _PreparedAssignment(
                escalation_reason=EscalationReason.RANKING_UNAVAILABLE, details={"error": "ranking_unavailable"},
            )

        if not ranking_response.candidates:
            return _PreparedAssignment(
                escalation_reason=(
                    EscalationReason.NO_ROUTE if ranking_response.no_route else EscalationReason.NO_CANDIDATES
                ),
                details={"rules_version": ranking_response.rules_version},
            )

        return _PreparedAssignment(
            candidates=tuple(sorted(ranking_response.candidates, key=lambda c: (c.rank, str(c.contractor_id)))),
            rules_version=ranking_response.rules_version,
        )

    async def _finalize_dispatch(
        self, snapshot: DispatchSnapshot, token: uuid.UUID, prepared: _PreparedAssignment,
    ) -> uuid.UUID | None:
        async with self._sessions.begin() as db:
            request, operation, now = await self._lock_dispatch(db, snapshot.id, snapshot.revision)
            self._assert_dispatch_owner(operation, token, now)
            resolved, result_id = await self._resolve_existing_dispatch(db, request, operation, token=token)
            if resolved:
                return result_id
            now = await database_now(db)
            self._assert_dispatch_owner(operation, token, now)
            assignment, action = await self._persist_first_assignment(db, operation, prepared, now)
            await self._execute_m5_action(db, action)
            finished_at = await database_now(db)
            self._assert_dispatch_owner(operation, token, finished_at)
            finish(operation, DispatchState.COMPLETED, finished_at)
            log_transition(operation, "completed")
            return assignment.id

    @staticmethod
    def _assert_dispatch_owner(operation: DispatchOperation | None, token: uuid.UUID, now: datetime) -> None:
        if not owns(operation, token, now):
            if operation is not None:
                log_transition(operation, "finalization_rejected")
            raise DispatchOwnershipLost()

    async def _persist_first_assignment(
        self, db: AsyncSession, operation: DispatchOperation, prepared: _PreparedAssignment, now: datetime,
    ) -> tuple[Assignment, _PendingM5Action]:
        recommendation = None
        if prepared.candidates:
            recommendation = Recommendation(
                request_id=operation.request_id, request_revision=operation.request_revision,
                rules_version=prepared.rules_version,
                candidates=[candidate.model_dump(mode="json") for candidate in prepared.candidates],
            )
        assignment = Assignment(
            request_id=operation.request_id, request_revision=operation.request_revision,
            recommendation=recommendation, status=AssignmentStatus.SEARCHING, current_attempt_order=0,
            window_started_at=operation.created_at, window_expires_at=operation.cascade_deadline_at,
        )
        db.add(assignment)
        await db.flush()
        if prepared.escalation_reason is not None:
            action = await self._escalate_locked(
                db, assignment, reason=prepared.escalation_reason, details=prepared.details or {}, now=now,
            )
        else:
            action = await self._advance_or_escalate_locked(
                db, assignment, recommendation_candidates=list(prepared.candidates), tried_contractor_ids=set(), now=now,
            )
        await db.flush()
        return assignment, action

    async def accept_attempt(
        self,
        assignment_id: uuid.UUID,
        attempt_id: uuid.UUID,
        *,
        now: datetime | None = None,
    ) -> Assignment:
        """Фиксирует согласие исполнителя и завершает подбор (dispatching -> assigned)."""
        expired_error = False

        async with self._sessions.begin() as db:
            assignment = await self._load_assignment_for_update(db, assignment_id)
            current_time = await _decision_time(db, now)
            attempt = self._find_attempt(assignment, attempt_id)
            action = _PendingM5Action()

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
                assignment.assigned_price = attempt.estimated_price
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

                action = _PendingM5Action(
                    confirmed=AssignmentConfirmedEvent(
                        assignment_id=assignment.id,
                        request_id=assignment.request_id,
                        contractor_id=attempt.contractor_id,
                        estimated_arrival_minutes=eta_minutes,
                        estimated_price=_to_float_or_none(attempt.estimated_price),
                        assigned_at=current_time,
                    )
                )

            await db.flush()
            await self._execute_m5_action(db, action)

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
        expired_error = False

        async with self._sessions.begin() as db:
            assignment = await self._load_assignment_for_update(db, assignment_id)
            current_time = await _decision_time(db, now)
            attempt = self._find_attempt(assignment, attempt_id)
            action = _PendingM5Action()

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

            await db.flush()
            await self._execute_m5_action(db, action)

        if expired_error:
            raise AttemptExpiredError()
        return await self.get_assignment(assignment_id)

    async def process_expired_attempts(
        self,
        *,
        now: datetime | None = None,
    ) -> list[uuid.UUID]:
        """Обрабатывает просроченные офферы и истёкшие SLA-окна по всем активным подборам."""
        async with self._sessions() as db:
            current_time = await _decision_time(db, now)
            expired_attempt_exists = exists(
                select(AssignmentAttempt.id).where(
                    AssignmentAttempt.assignment_id == Assignment.id,
                    AssignmentAttempt.status == AttemptStatus.OFFERED,
                    AssignmentAttempt.expires_at <= current_time,
                )
            )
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
            changed = False

            async with self._sessions.begin() as db:
                try:
                    assignment = await self._load_assignment_for_update(db, assignment_id, skip_locked=True)
                except AssignmentNotFoundError:
                    # Строка занята другим воркером или обработчиком ответа.
                    continue
                if assignment.status != AssignmentStatus.SEARCHING:
                    continue

                if now is None:
                    current_time = await database_now(db)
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
                    await db.flush()
                    await self._execute_m5_action(db, action)
                    changed = True

            if changed:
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

    async def _load_assignment_for_update(
        self,
        db: AsyncSession,
        assignment_id: uuid.UUID,
        *,
        skip_locked: bool = False,
    ) -> Assignment:
        assignment = await db.scalar(
            select(Assignment)
            .where(Assignment.id == assignment_id)
            .with_for_update(skip_locked=skip_locked)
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
    ) -> _PendingM5Action:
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
            base_price=_to_decimal_or_none(chosen_ranked.base_price),
            price_per_minute=_to_decimal_or_none(chosen_ranked.price_per_minute),
            estimated_price=_to_decimal_or_none(chosen_ranked.estimated_price),
            status=AttemptStatus.OFFERED,
            offered_at=now,
            expires_at=attempt_expires_at,
        )
        db.add(attempt)
        assignment.current_attempt_order = next_order
        await db.flush()

        request = await db.get(ServiceRequest, assignment.request_id)
        snapshot = await operator_snapshot(db, request) if request else None
        offer = OfferNotification(
            assignment_id=assignment.id,
            attempt_id=attempt.id,
            request_id=assignment.request_id,
            contractor_id=chosen_contractor.id,
            company_name=chosen_contractor.name,
            contact_phone=chosen_contractor.contact_phone,
            attempt_order=next_order,
            city=snapshot.city if snapshot else "",
            location_address=snapshot.location_address if snapshot else "",
            destination_address=snapshot.destination_address if snapshot else "",
            vehicle_category=snapshot.vehicle_category if snapshot else "",
            eta_to_pickup_seconds=chosen_ranked.eta_to_pickup_seconds,
            estimated_price=chosen_ranked.estimated_price,
            expires_at=attempt_expires_at,
        )
        return _PendingM5Action(offer=offer)

    async def _escalate_locked(
        self,
        db: AsyncSession,
        assignment: Assignment,
        *,
        reason: EscalationReason,
        details: dict[str, Any],
        now: datetime,
    ) -> _PendingM5Action:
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
        return _PendingM5Action(escalation=event)

    async def _execute_m5_action(
        self,
        db: AsyncSession,
        action: _PendingM5Action | None,
    ) -> None:
        if action is None:
            return
        if action.offer is not None:
            await self._module5_client.send_offer(db, action.offer)
        if action.confirmed is not None:
            await self._module5_client.notify_assigned(db, action.confirmed)
        if action.escalation is not None:
            await self._module5_client.notify_escalation(db, action.escalation)
