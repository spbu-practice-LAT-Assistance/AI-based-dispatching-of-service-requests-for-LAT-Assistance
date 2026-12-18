import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.assignment import Assignment, AssignmentStatus
from services import module5_client
from services.assignment_completion import (
    AssignmentCompletionConflictError,
    AssignmentCompletionNotFoundError,
    complete_assignment,
)
from services.contractor_rating import ContractorRatingService
from services.sla import complete_execution, deadline_met, utcnow

router = APIRouter(tags=["SLA и эскалации"])


@router.post(
    "/api/v1/requests/{request_id}/complete",
    summary="Согласованно завершить услугу: SLA, статусы, ёмкость и рейтинг",
    responses={
        404: {"description": "Назначение не найдено"},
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
        case = await complete_execution(db, request_id, completed_at)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None

    result = await db.scalars(
        select(Assignment)
        .where(
            Assignment.request_id == request_id,
            Assignment.status == AssignmentStatus.ASSIGNED,
            Assignment.assigned_contractor_id.is_not(None),
        )
        .order_by(Assignment.window_started_at.desc())
        .limit(1)
    )
    assignment = result.first()
    if assignment is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Заявка не назначена исполнителю",
        )

    try:
        completion = await complete_assignment(db, assignment.id, completed_at)
    except AssignmentCompletionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.code) from None
    except AssignmentCompletionConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.code) from None

    met = deadline_met(case, completed_at)
    rating = await ContractorRatingService(db).record_closed_order(
        contractor_id=assignment.assigned_contractor_id,
        order_id=str(request_id),
        deadline_met=met,
        successful=True,
        completed_at=completed_at,
    )
    # Пуш заказчику — только после успешного коммита всего завершения;
    # повторный /complete не доходит сюда (complete_execution отдаёт 409).
    await module5_client.push_customer_completed(db, request_id)
    return {
        "request_id": str(request_id),
        "completed_at": completed_at,
        "deadline_met": met,
        "contractor_id": assignment.assigned_contractor_id,
        "assignment_status": completion.status.value,
        "assignment_transitioned": completion.transitioned,
        "rating_score": rating.score,
        "rating_is_neutral": rating.is_neutral,
    }
