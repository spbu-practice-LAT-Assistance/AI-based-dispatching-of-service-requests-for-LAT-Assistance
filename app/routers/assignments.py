from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status

import database
from schemas.assignment import (
    AssignmentResponse,
    OperatorClarificationRequest,
    OperatorClarificationResponse,
    ProcessTimeoutsResponse,
    RejectAttemptRequest,
)
from services.assignment_clarification import RevisionConflict
from services.request_dispatch import DispatchCode, DispatchError
from services.assignment_service import (
    AssignmentNotFoundError,
    AssignmentService,
    AttemptConflictError,
    AttemptExpiredError,
    AttemptNotFoundError,
)

router = APIRouter(prefix="/api/v1/assignments", tags=["Подбор и назначение"])


def get_assignment_service() -> AssignmentService:
    return AssignmentService(database.async_session)


@router.post(
    "/requests/{request_id}/clarification",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Запросить у оператора уточнение полей заявки до начала подбора",
)
async def clarify_fields(
    request_id: uuid.UUID,
    payload: OperatorClarificationRequest,
    service: AssignmentService = Depends(get_assignment_service),
) -> OperatorClarificationResponse:
    try:
        return await service.clarify_fields(request_id, payload)
    except RevisionConflict:
        raise HTTPException(status_code=409, detail="revision_conflict") from None
    except DispatchError as exc:
        code = {DispatchCode.NOT_FOUND: 404, DispatchCode.STORAGE_UNAVAILABLE: 503}.get(exc.code, 409)
        raise HTTPException(status_code=code, detail=exc.code.value) from None


@router.get(
    "/{assignment_id}",
    response_model=AssignmentResponse,
    summary="Получить состояние процесса подбора по ID",
    responses={404: {"description": "Процесс подбора не найден"}},
)
async def get_assignment(
    assignment_id: uuid.UUID,
    service: AssignmentService = Depends(get_assignment_service),
) -> AssignmentResponse:
    try:
        assignment = await service.get_assignment(assignment_id)
    except AssignmentNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.code) from None
    return AssignmentResponse.model_validate(assignment)


@router.post(
    "/{assignment_id}/attempts/{attempt_id}/accept",
    response_model=AssignmentResponse,
    summary="Принять предложение заказа исполнителем",
    responses={
        404: {"description": "Подбор или попытка не найдены"},
        409: {"description": "Попытка уже неактивна, просрочена или исполнитель недоступен"},
    },
)
async def accept_attempt(
    assignment_id: uuid.UUID,
    attempt_id: uuid.UUID,
    service: AssignmentService = Depends(get_assignment_service),
) -> AssignmentResponse:
    try:
        assignment = await service.accept_attempt(assignment_id, attempt_id)
    except (AssignmentNotFoundError, AttemptNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.code) from None
    except (AttemptConflictError, AttemptExpiredError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.code) from None
    return AssignmentResponse.model_validate(assignment)


@router.post(
    "/{assignment_id}/attempts/{attempt_id}/reject",
    response_model=AssignmentResponse,
    summary="Отклонить предложение и перейти к следующему кандидату",
    responses={
        404: {"description": "Подбор или попытка не найдены"},
        409: {"description": "Попытка уже неактивна или просрочена"},
    },
)
async def reject_attempt(
    assignment_id: uuid.UUID,
    attempt_id: uuid.UUID,
    payload: RejectAttemptRequest | None = None,
    service: AssignmentService = Depends(get_assignment_service),
) -> AssignmentResponse:
    reason = payload.reason if payload is not None else None
    try:
        assignment = await service.reject_attempt(assignment_id, attempt_id, reason=reason)
    except (AssignmentNotFoundError, AttemptNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.code) from None
    except (AttemptConflictError, AttemptExpiredError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.code) from None
    return AssignmentResponse.model_validate(assignment)


@router.post(
    "/process-timeouts",
    response_model=ProcessTimeoutsResponse,
    summary="Проверить и обработать просроченные попытки и SLA-окна",
)
async def process_timeouts(
    service: AssignmentService = Depends(get_assignment_service),
) -> ProcessTimeoutsResponse:
    processed_ids = await service.process_expired_attempts()
    return ProcessTimeoutsResponse(
        processed_count=len(processed_ids),
        processed_assignment_ids=processed_ids,
    )
