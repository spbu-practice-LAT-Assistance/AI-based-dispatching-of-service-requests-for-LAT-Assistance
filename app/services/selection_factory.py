from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import database
from config import Settings
from services.module3_ranking_client import Module3RankingClient
from services.module5_client import Module5ClientImpl
from services.selection_contracts import (
    Module5Client,
    NotificationServiceError,
    RankingClient,
    RankingServiceError,
)


def create_ranking_client(
    settings: Settings,
    *,
    sessions: async_sessionmaker[AsyncSession] | None = None,
) -> RankingClient:
    if settings.SELECTION_RANKING_PROVIDER == "module3":
        return Module3RankingClient(settings, database.async_session if sessions is None else sessions)
    raise RankingServiceError(
        f"Провайдер ранжирования '{settings.SELECTION_RANKING_PROVIDER}' не поддерживается"
    )


def create_module5_client(settings: Settings) -> Module5Client:
    if settings.SELECTION_NOTIFICATION_PROVIDER == "module5":
        return Module5ClientImpl()
    raise NotificationServiceError(
        f"Провайдер уведомлений/эскалаций '{settings.SELECTION_NOTIFICATION_PROVIDER}' не поддерживается"
    )