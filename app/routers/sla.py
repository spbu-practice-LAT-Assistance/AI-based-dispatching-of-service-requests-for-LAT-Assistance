import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from services.assignment_completion import (
    AssignmentCompletionConflictError,
    complete_assignment,
    lock_completion_context,
)
from services.contractor_rating import ContractorRatingService
from services.sla import complete_execution, deadline_met, utcnow

router = APIRouter(tags=["SLA и эскалации"])


@router.post(
    "/api/v1/requests/{request_id}/complete",
    summary="Согласованно завершить услугу: SLA, статусы, ёмкость и рейтинг",
    responses={
        409: {"description": "Нет открытого SLA-контроля исполнения, назначенного исполнителя или невалидный статус"},
    },
)
async def complete_request(
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict:
    """Завершает услугу одной транзакцией: закрывает SLA-контроль исполнения,
    переводит назначение и заявку в completed, освобождает ёмкость исполнителя
    (сервис МС2 complete_assignment) и пересчитывает рейтинг.

    Исполнитель берётся из назначения. Результат для рейтинга сохраняется по
    паре contractor_id и order_id. Любой сбой откатывает всё завершение целиком.
    """
    completed_at = utcnow()
    try:
        context = await lock_completion_context(db, request_id)
        assignment = context.assignment
        case = await complete_execution(db, request_id, assignment.id, completed_at)
        await complete_assignment(db, context, completed_at)
    except AssignmentCompletionConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.code) from None
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None

    met = deadline_met(case, completed_at)
    rating = await ContractorRatingService(db).record_closed_order(
        contractor_id=assignment.assigned_contractor_id,
        order_id=str(request_id),
        deadline_met=met,
        successful=True,
        completed_at=completed_at,
        accepted_attempt_timestamps=context.accepted_attempt_timestamps,
    )
    return {
        "request_id": str(request_id),
        "completed_at": completed_at,
        "deadline_met": met,
        "contractor_id": assignment.assigned_contractor_id,
        "assignment_status": assignment.status.value,
        "assignment_transitioned": True,
        "rating_score": rating.score,
        "rating_is_neutral": rating.is_neutral,
    }
