"""Интерфейс оператора: очередь SLA-случаев и их отработка (модуль 5).

Оператор видит активные случаи (ожидание, нарушения, эскалации) и может
закрыть случай по итогам ручной обработки. Повторное закрытие отклоняется
409, как и повторное завершение услуги (/complete).
"""

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.sla_case import SlaCase, SlaCaseState
from routers.assignments import get_assignment_service
from schemas.assignment import AssignmentResponse, OperatorAnswer
from services.assignment_clarification import InvalidAnswer, RevisionConflict, SOURCE
from services.assignment_service import AssignmentService
from services.request_dispatch import DispatchCode, DispatchError
from services import sla as sla_service

router = APIRouter(tags=["Очередь эскалаций (оператор)"])

ACTIVE_STATES = (
    SlaCaseState.OPEN,
    SlaCaseState.VIOLATED,
    SlaCaseState.ESCALATED,
)


def _case_dict(case: SlaCase) -> dict[str, Any]:
    return {
        "id": str(case.id),
        "request_id": str(case.request_id),
        "stage": case.stage.value,
        "state": case.state.value,
        "violation_reason": case.violation_reason.value if case.violation_reason else None,
        "deadline": case.deadline,
        "details": {k: v for k, v in case.details.items() if k != "answers"} if case.details else case.details,
        "created_at": case.created_at,
        "escalated_at": case.escalated_at,
        "closed_at": case.closed_at,
    }


@router.get(
    "/api/v1/escalations",
    summary="Очередь SLA-случаев для оператора",
)
async def list_escalations(
    state: SlaCaseState | None = Query(
        default=None, description="Фильтр по состоянию; без фильтра — активные случаи"
    ),
    limit: int = Query(default=100, ge=1, le=500),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict[str, Any]:
    """Возвращает активные случаи (open, violated, escalated), срочные первыми.

    Явный параметр state позволяет запросить и закрытые случаи для истории.
    """
    states = [state] if state is not None else list(ACTIVE_STATES)
    cases = await sla_service.fetch_case_queue(
        db, states=states, limit=limit, hide_pending_clarification=state is None
    )
    return {
        "count": len(cases),
        "cases": [_case_dict(case) for case in cases],
    }


@router.post("/api/v1/escalations/{case_id}/answer", summary="Передать все уточнения в МС2 и запустить подбор")
async def answer_clarification(
    case_id: uuid.UUID, payload: OperatorAnswer,
    service: AssignmentService = Depends(get_assignment_service),
) -> AssignmentResponse:
    try:
        result = await service.submit_operator_answer(case_id, payload)
    except InvalidAnswer as exc:
        raise HTTPException(422, detail={"code": "invalid_operator_fields", "fields": exc.fields}) from None
    except RevisionConflict:
        raise HTTPException(409, detail="stale_clarification") from None
    except DispatchError as exc:
        raise HTTPException(404 if exc.code == DispatchCode.NOT_FOUND else 409, detail=exc.code.value) from None
    return AssignmentResponse.model_validate(result)


@router.post(
    "/api/v1/escalations/{case_id}/resolve",
    summary="Закрыть случай оператором",
    responses={
        404: {"description": "Случай не найден"},
        409: {"description": "Случай уже закрыт"},
    },
)
async def resolve_escalation(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict[str, Any]:
    """Закрывает активный случай по итогам ручной обработки оператором.

    Однократно: повторный вызов для закрытого случая возвращает 409.
    Гонка двух операторов решается атомарным условным UPDATE.
    """
    current = await db.get(SlaCase, case_id, with_for_update=True)
    if current and (current.details or {}).get("source_reason") == SOURCE:
        raise HTTPException(409, detail="operator_answer_required")
    case = await sla_service.resolve_case(db, case_id, now=sla_service.utcnow())
    if case is None:
        existing = await sla_service.fetch_case(db, case_id)
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="case_not_found"
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="case_already_closed"
        )
    await db.commit()
    return _case_dict(case)
