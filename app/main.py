from __future__ import annotations

import asyncio
import logging
from asyncio import timeout
from contextlib import asynccontextmanager, suppress
from typing import Any

from fastapi import FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_fastapi_instrumentator import Instrumentator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from config import settings
import database
from database import engine
import redis_client
from routers.assignments import router as assignments_router
from routers.contractors import router as contractors_router
from routers.escalations import router as escalations_router
from routers.requests import router as requests_router
from routers.routing import router as routing_router
from routers.sla import router as sla_router
from services.assignment_clarification import AwaitingOperator
from services.assignment_service import AssignmentService
from services.contractor_binding import sync_delivery_chats
from services.dispatch_recovery import DispatchRecovery
from services import clarification as clarification_service
from services import module5_client
from services import sla as sla_service



async def _assignment_timeout_watcher() -> None:
    """Фоновая проверка истёкших попыток и SLA-окон подбора."""
    service = AssignmentService(database.async_session)
    while True:
        try:
            await asyncio.sleep(settings.DISPATCH_TIMEOUT_POLL_INTERVAL_SECONDS)
            await service.process_expired_attempts()
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).exception(
                "Ошибка фоновой обработки тайм-аутов назначений"
            )


async def _sla_overdue_watcher() -> None:
    """Фоновая фиксация просроченных SLA-случаев (модуль 5)."""
    while True:
        try:
            await asyncio.sleep(settings.SLA_OVERDUE_CHECK_INTERVAL_SECONDS)
            async with database.async_session() as db:
                violated = await sla_service.mark_overdue_violations(
                    db, sla_service.utcnow()
                )
                if violated:
                    await db.commit()
                    logging.getLogger(__name__).warning(
                        "МС5: зафиксирована просрочка SLA (execution_overdue), "
                        "случаи на ручной разбор оператору: %s",
                        [str(case.id) for case in violated],
                    )
                    for case in violated:
                        await module5_client.push_operator_case(db, case)
                else:
                    await db.rollback()
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).exception(
                "Ошибка фоновой проверки просрочки SLA"
            )


async def _clarification_watcher() -> None:
    """Фоновое уточнение данных у заказчиков и контроль ожидания (модуль 5)."""
    while True:
        try:
            await asyncio.sleep(settings.CLARIFICATION_CHECK_INTERVAL_SECONDS)
            async with database.async_session() as db:
                now = sla_service.utcnow()
                started = await clarification_service.process_pending(
                    db, now, settings.CLARIFICATION_WAIT_SECONDS
                )
                outcome = await clarification_service.process_overdue(
                    db,
                    now=now,
                    wait_seconds=settings.CLARIFICATION_WAIT_SECONDS,
                    max_notices=settings.CLARIFICATION_MAX_NOTICES,
                )
                handled = (
                    started
                    + outcome["repeated"]
                    + outcome["escalated"]
                    + outcome["closed"]
                )
                if handled:
                    await db.commit()
                    logging.getLogger(__name__).info(
                        "МС5: уточнения у заказчиков — новых: %s, повторных: %s, "
                        "эскалаций оператору: %s, закрыто устаревших: %s",
                        len(started),
                        len(outcome["repeated"]),
                        len(outcome["escalated"]),
                        len(outcome["closed"]),
                    )
                    for case in outcome["escalated"]:
                        await module5_client.push_operator_case(db, case)
                else:
                    await db.rollback()
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).exception(
                "Ошибка фоновой обработки уточнений у заказчиков"
            )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # После загрузки исполнителей и до запуска обработки заявок.
    async with database.async_session.begin() as db:
        await sync_delivery_chats(db, settings.TELEGRAM_CONTRACTOR_CHAT_ID)
    await redis_client.connect_redis()
    tasks = [asyncio.create_task(_assignment_timeout_watcher())]
    if settings.SLA_OVERDUE_CHECK_ENABLED:
        tasks.append(asyncio.create_task(_sla_overdue_watcher()))
    if settings.CLARIFICATION_CHECK_ENABLED:
        tasks.append(asyncio.create_task(_clarification_watcher()))
    try:
        if settings.DISPATCH_RECOVERY_ENABLED:
            recovery = DispatchRecovery(database.async_session, settings, AssignmentService(database.async_session))
            tasks.append(asyncio.create_task(recovery.run()))
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        await redis_client.disconnect_redis()
        await engine.dispose()


app = FastAPI(
    title=settings.APP_NAME,
    description="Система автоматической диспетчеризации сервисных заявок автопомощи для «ЛАТ Ассистанс».",
    version="0.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Prometheus метрики
Instrumentator().instrument(app).expose(app, endpoint="/metrics")

# Подключение роутеров
app.include_router(requests_router)
app.include_router(assignments_router)
app.include_router(contractors_router)
app.include_router(routing_router)
app.include_router(sla_router)
app.include_router(escalations_router)


@app.exception_handler(AwaitingOperator)
async def waiting_for_operator(request: Request, exc: AwaitingOperator) -> Response:
    return JSONResponse(exc.result.model_dump(mode="json"), status_code=202)


@app.exception_handler(RequestValidationError)
async def request_validation_error(request: Request, exc: RequestValidationError) -> Response:
    # Ошибка валидации модели может содержать всё тело запроса в поле input.
    errors = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)


@app.exception_handler(ResponseValidationError)
async def response_validation_error(request: Request, exc: ResponseValidationError) -> Response:
    logging.getLogger(__name__).error("Некорректная схема ответа API")
    return JSONResponse({"detail": "invalid_response"}, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)


@app.exception_handler(DBAPIError)
async def database_error(request: Request, exc: DBAPIError) -> Response:
    # DETAIL от PostgreSQL может содержать поля заявки даже при hide_parameters.
    logging.getLogger(__name__).error("Ошибка PostgreSQL (%s)", type(exc).__name__)
    return PlainTextResponse("Internal Server Error", status_code=500)


@app.get(
    "/health",
    summary="Проверка жизнеспособности сервиса (healthcheck)",
    tags=["Служебные"],
)
async def health_check(response: Response) -> dict[str, Any]:
    """Проверка доступности API, PostgreSQL и Redis."""
    db_healthy = False
    redis_healthy = False

    try:
        async with timeout(2), engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            db_healthy = True
    except Exception:
        db_healthy = False

    try:
        async with timeout(2):
            if redis_client.redis_client:
                await redis_client.redis_client.ping()
                redis_healthy = True
    except Exception:
        redis_healthy = False

    overall_status = "ok" if (db_healthy and redis_healthy) else "degraded"
    if overall_status == "degraded":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return {
        "status": overall_status,
        "database": db_healthy,
        "redis": redis_healthy,
        "version": "0.1.0",
    }


@app.get(
    "/",
    summary="Информация о сервисе",
    tags=["Служебные"],
)
async def root() -> dict[str, Any]:
    return {
        "service": settings.APP_NAME,
        "version": "0.1.0",
        "docs": "/docs",
        "metrics": "/metrics",
        "health": "/health",
        "requests_api": "/api/v1/requests",
        "assignments_api": "/api/v1/assignments",
    }
