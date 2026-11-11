from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, status
from fastapi.middleware.cors import CORSMiddleware
from prometheus_fastapi_instrumentator import Instrumentator
from sqlalchemy import text

from config import settings
from database import Base, engine
import redis_client
from routers.requests import router as requests_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: создание таблиц (в dev окружении) и подключение Redis
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        await redis_client.connect_redis()
    except Exception as e:
        print(f"[WARN] Ошибка подключения к Redis при старте: {e}")

    yield

    # Shutdown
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


@app.get(
    "/health",
    summary="Проверка жизнеспособности сервиса (healthcheck)",
    tags=["Служебные"],
)
async def health_check() -> dict[str, Any]:
    """Проверка доступности API, PostgreSQL и Redis."""
    db_healthy = False
    redis_healthy = False

    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            db_healthy = True
    except Exception:
        db_healthy = False

    try:
        if redis_client.redis_client:
            await redis_client.redis_client.ping()
            redis_healthy = True
    except Exception:
        redis_healthy = False

    overall_status = "ok" if (db_healthy and redis_healthy) else "degraded"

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
    }
