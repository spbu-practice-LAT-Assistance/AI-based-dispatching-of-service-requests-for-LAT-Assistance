from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.contractor import Contractor
from schemas.contractor_rating import ClosedOrderIn, ContractorOut
from services.contractor_rating import ContractorRatingService

router = APIRouter(prefix="/api/v1/ratings", tags=["Рейтинг исполнителей"])


@router.get("/contractors", response_model=list[ContractorOut], summary="Список исполнителей")
async def list_contractors(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Contractor).order_by(Contractor.id))
    return list(result.scalars().all())


@router.post("/seed-demo", status_code=status.HTTP_201_CREATED, summary="Добавить пять тестовых исполнителей")
async def seed_demo(db: AsyncSession = Depends(get_db)):
    await ContractorRatingService(db).seed_demo_contractors()
    return {"status": "ok", "message": "Демонстрационные исполнители добавлены без перезаписи существующих"}


@router.post("/closed-order", summary="Сохранить закрытую заявку и пересчитать рейтинг исполнителя")
async def closed_order(data: ClosedOrderIn, db: AsyncSession = Depends(get_db)):
    try:
        rating = await ContractorRatingService(db).record_closed_order(**data.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    return {
        "contractor_id": rating.contractor_id,
        "score": rating.score,
        "is_neutral": rating.is_neutral,
        "total_orders": rating.total_orders,
        "evidence_orders": rating.evidence_orders,
        "updated_at": rating.updated_at,
    }
