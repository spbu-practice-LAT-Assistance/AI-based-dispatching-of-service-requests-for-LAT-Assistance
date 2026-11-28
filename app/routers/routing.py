from fastapi import APIRouter, HTTPException, status

from config import settings
from schemas.routing import RoutePlan, RoutingRequest
from services.routing import RoutingError, create_routing_service

router = APIRouter(prefix="/api/v1/routing", tags=["Маршрутизация"])


@router.post(
    "/plan",
    summary="Рассчитать подачу эвакуатора и перевозку",
    responses={
        404: {"description": "Демонстрационный API отключён"},
        503: {"description": "Маршрутизатор не настроен"},
    },
)
async def route_plan(data: RoutingRequest) -> RoutePlan:
    if not settings.ROUTING_DEMO_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="routing_demo_disabled")
    try:
        async with create_routing_service(
            settings.ROUTING_PROVIDER, settings.YANDEX_ROUTER_API_KEY,
            timeout_seconds=settings.YANDEX_ROUTER_TIMEOUT_SECONDS,
        ) as routing:
            return await routing.plan(data)
    except RoutingError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=exc.reason.value) from None
