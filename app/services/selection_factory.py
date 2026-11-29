from __future__ import annotations

from config import Settings
from services.mock_module5 import MockModule5Client
from services.mock_ranking import MockRankingClient
from services.selection_contracts import (
    Module5Client,
    NotificationServiceError,
    RankingClient,
    RankingServiceError,
)


def create_ranking_client(settings: Settings) -> RankingClient:
    if settings.SELECTION_RANKING_PROVIDER == "mock":
        return MockRankingClient()
    raise RankingServiceError(
        f"Провайдер ранжирования '{settings.SELECTION_RANKING_PROVIDER}' ещё не подключён"
    )


def create_module5_client(settings: Settings) -> Module5Client:
    if settings.SELECTION_NOTIFICATION_PROVIDER == "mock":
        return MockModule5Client()
    if settings.SELECTION_NOTIFICATION_PROVIDER == "module5":
        from services.module5_client import Module5ClientImpl

        return Module5ClientImpl()
    raise NotificationServiceError(
        f"Провайдер уведомлений/эскалаций '{settings.SELECTION_NOTIFICATION_PROVIDER}' ещё не подключён"
    )